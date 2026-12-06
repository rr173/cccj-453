"""Domain logic for group classes: sessions, group bookings, multi-group
swap sheets (pending confirmations) and roster-based check-in.

Why every write goes through one ``BEGIN IMMEDIATE`` transaction
-----------------------------------------------------------------
The interesting invariant is *cross-sheet capacity*: several pending swap
sheets can coexist, and a new booking or a new sheet must fit under every
possible outcome of the already-pending ones.  Since all writes are
serialised by SQLite write transactions, the checks below always run against
a stable committed snapshot and the commit is the linearisation point
(``op_log.seq`` keeps the same total order as the rest of the backend).

Timing
------
All times are server-side UTC ``YYYY-MM-DD HH:MM:SS``.  Expired pending
sheets do not hold seats: ``sweep_expired`` is run at the start of every
write transaction and lazily on read views, and again at server start.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .db import log_op
from .domain import (
    DomainError,
    _row,
    _rows,
    create_order,
    platform_view,
    platforms_map,
    version_graph,
)

# Safety caps so the exhaustive assignment search is always cheap.
MAX_SWAP_GROUPS = 15
MAX_PREFERENCES = 20


# ---------------------------------------------------------------------------
# Time helpers (server clock is authoritative)
# ---------------------------------------------------------------------------

def parse_utc(value: Any, field: str) -> str:
    """Normalise an incoming timestamp to SQLite UTC text (seconds)."""
    if not isinstance(value, str) or not value.strip():
        raise DomainError(400, "bad_time", f"{field} 必须是 UTC 时间字符串")
    text = value.strip().replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    raise DomainError(
        400, "bad_time",
        f"{field} 时间格式非法（应为 YYYY-MM-DD HH:MM:SS，UTC）: {value!r}")


def now_utc(conn) -> str:
    return conn.execute("SELECT datetime('now')").fetchone()[0]


def overlaps(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    """Half-open intervals; back-to-back (end == start) does NOT overlap."""
    return start_a < end_b and start_b < end_a


# ---------------------------------------------------------------------------
# Expiry sweep: expired pending sheets fail and release every seat/lock
# ---------------------------------------------------------------------------

def sweep_expired(conn) -> list[dict]:
    """Fail every pending sheet whose deadline has passed (server time).

    Idempotent; returns the sheets it just failed.  Safe inside any
    ``BEGIN IMMEDIATE`` transaction.
    """
    now = now_utc(conn)
    failed: list[dict] = []
    pending = _rows(conn,
                    "SELECT * FROM swap_sheets WHERE status='pending' ORDER BY id")
    for sheet in pending:
        if sheet["deadline_at"] <= now:
            _fail_sheet(conn, sheet, "expired",
                        f"已到截止时刻 {sheet['deadline_at']}（服务端时间 {now}）",
                        now=now)
            failed.append(sheet)
    return failed


def _fail_sheet(conn, sheet, reason: str, message: str, *, now: str | None = None) -> None:
    now = now or now_utc(conn)
    conn.execute(
        "UPDATE swap_sheets SET status='failed', resolved_at=?, fail_reason=? WHERE id=?",
        (now, reason, sheet["id"]))
    conn.execute(
        "UPDATE appointments SET pending_sheet_id=NULL "
        "WHERE pending_sheet_id=?", (sheet["id"],))
    log_op(conn, "swap_sheet_failed", "swap_sheet", sheet["id"],
           f"{sheet['sheet_no']} reason={reason}")


# ---------------------------------------------------------------------------
# Sessions (班次)
# ---------------------------------------------------------------------------

def create_session(conn, body: dict) -> dict:
    vid = body.get("route_version_id")
    if not vid:
        raise DomainError(400, "missing_fields",
                         "班次需要 route_version_id（现有线路版本）")
    v = _row(conn, "SELECT id FROM route_versions WHERE id=?", (vid,))
    if v is None:
        raise DomainError(404, "version_not_found",
                          f"线路版本 {vid} 不存在，不能排课")
    trainer = (body.get("trainer") or "").strip()
    if not trainer:
        raise DomainError(400, "missing_fields", "班次需要 trainer")
    start = parse_utc(body.get("start_at"), "start_at")
    end = parse_utc(body.get("end_at"), "end_at")
    if not (start < end):
        raise DomainError(400, "bad_time", "start_at 必须早于 end_at")
    capacity = body.get("capacity")
    if not isinstance(capacity, int) or capacity <= 0:
        raise DomainError(400, "bad_capacity", "capacity 必须是正整数")
    paid = 1 if body.get("paid") else 0

    cur = conn.execute(
        """INSERT INTO sessions
           (session_no, route_version_id, trainer, start_at, end_at, capacity,
            is_paid, note)
           VALUES ('',?,?,?,?,?,?,?)""",
        (vid, trainer, start, end, capacity, paid, body.get("note")))
    sid = cur.lastrowid
    conn.execute("UPDATE sessions SET session_no=? WHERE id=?",
                 (f"SES-{sid:04d}", sid))
    log_op(conn, "session_created", "session", sid,
           f"SES-{sid:04d} version={vid} {start}~{end} cap={capacity}"
           f"{' paid' if paid else ''}")
    return session_json(conn, sid)


def _session_row(conn, sid: int) -> dict:
    row = _row(conn, "SELECT * FROM sessions WHERE id=?", (sid,))
    if row is None:
        raise DomainError(404, "session_not_found", f"班次 {sid} 不存在")
    return row


def session_json(conn, sid: int) -> dict:
    s = _session_row(conn, sid)
    graph = version_graph(conn, s["route_version_id"])
    pmap = platforms_map(conn)
    now = now_utc(conn)
    if now < s["start_at"]:
        state = "upcoming"
    elif now < s["end_at"]:
        state = "in_progress"
    else:
        state = "ended"
    firm = _firm_seats(conn, sid)
    external = _external_worst_case_delta(conn, sid, ignore_sheet_id=None)
    return {
        "session_id": s["id"],
        "session_no": s["session_no"],
        "trainer": s["trainer"],
        "start_at": s["start_at"],
        "end_at": s["end_at"],
        "capacity": s["capacity"],
        "paid": bool(s["is_paid"]),
        "note": s["note"],
        "state": state,
        "route": {
            "route_id": graph["version"]["route_id"],
            "route_code": graph["version"]["route_code"],
            "route_name": graph["version"]["route_name"],
            "version_id": graph["version"]["id"],
            "version_no": graph["version"]["version_no"],
        },
        "entry_platform": platform_view(pmap, graph["entry_platform_id"]),
        "seats": {
            "firm": firm,
            "pending_worst_case_add": external,
            "worst_case_used": firm + external,
            "available_worst_case": s["capacity"] - firm - external,
        },
        "created_at": s["created_at"],
    }


def list_sessions(conn, *, include_ended: bool = False, route_id: int | None = None) -> list[dict]:
    sql = """
        SELECT s.id FROM sessions s
        JOIN route_versions rv ON rv.id = s.route_version_id
    """
    where, args = [], []
    if not include_ended:
        where.append("s.end_at > datetime('now')")
    if route_id is not None:
        where.append("rv.route_id = ?")
        args.append(route_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY s.start_at, s.id"
    return [session_json(conn, r["id"]) for r in _rows(conn, sql, tuple(args))]


# ---------------------------------------------------------------------------
# Seat accounting with multi-sheet outcome reasoning
# ---------------------------------------------------------------------------

def _firm_seats(conn, session_id: int) -> int:
    """Seats held by active arrangements right now (booked commitments)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(seat_count),0) AS n FROM arrangements "
        "WHERE session_id=? AND status='active'", (session_id,)).fetchone()
    return int(row["n"])


def _pending_sheets(conn) -> list[dict]:
    now = now_utc(conn)
    return _rows(conn,
                 "SELECT * FROM swap_sheets WHERE status='pending' ORDER BY id")


def _sheet_deltas(conn, sheet_id: int) -> dict[int, int]:
    """Net seat change per session if this sheet takes effect."""
    deltas: dict[int, int] = {}
    for e in _rows(conn, "SELECT * FROM swap_entries WHERE sheet_id=? ORDER BY id",
                   (sheet_id,)):
        if e["target_session_id"] is None:
            continue
        deltas[e["from_session_id"]] = deltas.get(e["from_session_id"], 0) - 1
        deltas[e["target_session_id"]] = deltas.get(e["target_session_id"], 0) + 1
    return deltas


def _external_worst_case_delta(conn, session_id: int,
                               ignore_sheet_id: int | None) -> int:
    """Sum of every *other* pending sheet's positive inflow into a session.

    A new commitment must fit even if all other pending sheets independently
    take effect, so only their positive deltas count against the capacity.
    """
    total = 0
    for sheet in _pending_sheets(conn):
        if ignore_sheet_id is not None and sheet["id"] == ignore_sheet_id:
            continue
        total += max(0, _sheet_deltas(conn, sheet["id"]).get(session_id, 0))
    return total


def _session_fits(conn, session_id: int, extra_seats: int,
                  ignore_sheet_id: int | None = None) -> bool:
    s = _session_row(conn, session_id)
    used = _firm_seats(conn, session_id) + extra_seats
    used += _external_worst_case_delta(conn, session_id, ignore_sheet_id)
    return used <= s["capacity"]


# ---------------------------------------------------------------------------
# Member commitments
# ---------------------------------------------------------------------------

def _member_rows(conn, appointment_id: int) -> list[dict]:
    return _rows(conn,
                 "SELECT * FROM appointment_members WHERE appointment_id=? ORDER BY ord, id",
                 (appointment_id,))


def member_codes(conn, appointment_id: int) -> list[str]:
    return [r["member_code"] for r in _member_rows(conn, appointment_id)]


def _member_session_intervals(conn, member_code: str) -> list[dict]:
    """All sessions the member may end up attending, each tagged firm/tentative."""
    out: list[dict] = []
    appt_ids = [r["appointment_id"] for r in _rows(conn,
        """SELECT DISTINCT appointment_id FROM appointment_members WHERE member_code=?""",
        (member_code,))]
    if not appt_ids:
        return out
    qmarks = ",".join("?" * len(appt_ids))
    # Firm commitments: active arrangements of still-booked appointments.
    for r in _rows(conn, f"""
            SELECT DISTINCT a.id AS arrangement_id, a.session_id,
                   s.start_at, s.end_at
            FROM arrangements a
            JOIN sessions s ON s.id = a.session_id
            JOIN appointments ap ON ap.id = a.appointment_id
            WHERE a.status='active' AND ap.status='booked'
              AND a.appointment_id IN ({qmarks})
            ORDER BY s.start_at
        """, tuple(appt_ids)):
        out.append({**dict(r), "kind": "firm"})
    # Tentative commitments: pending sheets that involve one of these appts.
    for r in _rows(conn, f"""
            SELECT e.sheet_id, e.appointment_id, e.from_session_id,
                   e.target_session_id, sf.start_at AS from_start,
                   sf.end_at AS from_end, st.start_at AS target_start,
                   st.end_at AS target_end
            FROM swap_entries e
            JOIN swap_sheets sh ON sh.id = e.sheet_id
            JOIN sessions sf ON sf.id = e.from_session_id
            LEFT JOIN sessions st ON st.id = e.target_session_id
            WHERE sh.status='pending' AND e.appointment_id IN ({qmarks})
        """, tuple(appt_ids)):
        out.append({"session_id": r["from_session_id"],
                    "start_at": r["from_start"], "end_at": r["from_end"],
                    "kind": "tentative", "sheet_id": r["sheet_id"],
                    "role": "from"})
        if r["target_session_id"] is not None:
            out.append({"session_id": r["target_session_id"],
                        "start_at": r["target_start"], "end_at": r["target_end"],
                        "kind": "tentative", "sheet_id": r["sheet_id"],
                        "role": "target"})
    return out


def _member_can_attend(conn, member_code: str, start_at: str, end_at: str,
                       *, ignore_sheet_id: int | None = None) -> bool:
    for c in _member_session_intervals(conn, member_code):
        if ignore_sheet_id is not None and c.get("sheet_id") == ignore_sheet_id:
            continue
        if overlaps(start_at, end_at, c["start_at"], c["end_at"]):
            return False
    return True


def _group_members_can_attend(conn, members: list[str], session_row: dict,
                              *, ignore_sheet_id: int | None = None) -> list[str]:
    """Return member codes that would clash with this session."""
    clashes = []
    for code in members:
        if not _member_can_attend(conn, code, session_row["start_at"],
                                  session_row["end_at"],
                                  ignore_sheet_id=ignore_sheet_id):
            clashes.append(code)
    return clashes


# ---------------------------------------------------------------------------
# Appointments (团体预约 / 退约)
# ---------------------------------------------------------------------------

def book_appointment(conn, body: dict) -> dict:
    sid = body.get("session_id")
    if not sid:
        raise DomainError(400, "missing_fields", "预约需要 session_id")
    session = _session_row(conn, sid)
    now = now_utc(conn)
    if now >= session["start_at"]:
        raise DomainError(409, "session_already_started",
                          "整组预约必须在开课前办理，该班次已开课/结束")
    members = body.get("member_codes")
    if not isinstance(members, list) or not members:
        raise DomainError(400, "missing_fields",
                         "member_codes 必须是非空的成员编号数组")
    if not all(isinstance(x, str) and x.strip() for x in members):
        raise DomainError(400, "bad_member", "成员编号必须是非空字符串")
    members = [x.strip() for x in members]
    if len(set(members)) != len(members):
        raise DomainError(400, "duplicate_member", "名单内成员编号不能重复")
    leader = (body.get("leader_code") or members[0]).strip()
    if leader not in members:
        raise DomainError(400, "bad_leader", "组长必须在名单内")

    # 成员时间承诺：与所有确定的、以及待确认单里仍可能的班次都不能重叠。
    for code in members:
        clashing = [c for c in _member_session_intervals(conn, code)
                    if overlaps(session["start_at"], session["end_at"],
                                c["start_at"], c["end_at"])]
        if clashing:
            raise DomainError(
                409, "member_time_conflict",
                f"成员 {code} 在该时段已有/可能有重叠班次（首尾相接允许）",
                {"member_code": code,
                 "conflicts": [{"session_id": c["session_id"],
                                "start_at": c["start_at"],
                                "end_at": c["end_at"], "kind": c["kind"]}
                               for c in clashing]})

    # 容量：在其他待确认单每种结果下都要放得下。
    if not _session_fits(conn, sid, len(members)):
        raise DomainError(
            409, "session_full",
            "班次容量不足：计入其他待确认换班单的最坏情况后仍放不下该组",
            {"session_id": sid, "capacity": session["capacity"],
             "firm_seats": _firm_seats(conn, sid),
             "pending_worst_case_add":
                 _external_worst_case_delta(conn, sid, None)})

    cur = conn.execute(
        "INSERT INTO appointments (appt_no, leader_code) VALUES ('',?)",
        (leader,))
    aid = cur.lastrowid
    conn.execute("UPDATE appointments SET appt_no=? WHERE id=?",
                 (f"APT-{aid:04d}", aid))
    for ord_i, code in enumerate(members):
        conn.execute(
            "INSERT INTO appointment_members (appointment_id, member_code, ord) "
            "VALUES (?,?,?)", (aid, code, ord_i))
    acur = conn.execute(
        """INSERT INTO arrangements
           (arr_no, appointment_id, session_id, seat_count, status, source)
           VALUES ('',?,?,?, 'active', 'booking')""",
        (aid, sid, len(members)))
    arid = acur.lastrowid
    conn.execute("UPDATE arrangements SET arr_no=? WHERE id=?",
                 (f"ARR-{arid:04d}", arid))
    log_op(conn, "appointment_booked", "appointment", aid,
           f"APT-{aid:04d} session={session['session_no']} size={len(members)}")
    return appointment_json(conn, aid)


def cancel_appointment(conn, appointment_id: int, body: dict | None = None) -> dict:
    appt = _row(conn, "SELECT * FROM appointments WHERE id=?", (appointment_id,))
    if appt is None:
        raise DomainError(404, "appointment_not_found",
                          f"团体预约 {appointment_id} 不存在")
    if appt["status"] != "booked":
        raise DomainError(409, "appointment_closed",
                          f"预约状态为 {appt['status']}，不能退约")
    arr = _row(conn,
               "SELECT * FROM arrangements WHERE appointment_id=? AND status='active' "
               "ORDER BY id DESC LIMIT 1", (appointment_id,))
    session = _session_row(conn, arr["session_id"])
    now = now_utc(conn)
    if now >= session["start_at"]:
        raise DomainError(409, "session_already_started",
                          "整组退约必须在开课前办理，该班次已开课/结束")

    # 退约使涉及的待确认换班单整张失效，其他组留在原班。
    if appt["pending_sheet_id"]:
        sheet = _row(conn, "SELECT * FROM swap_sheets WHERE id=?",
                     (appt["pending_sheet_id"],))
        if sheet and sheet["status"] == "pending":
            _fail_sheet(conn, sheet, "appointment_cancelled",
                        f"组 {appt['appt_no']} 办理退约，整张换班单失效")

    conn.execute(
        "UPDATE arrangements SET status='void', voided_at=datetime('now'), "
        "void_reason='appointment_cancelled' WHERE id=?", (arr["id"],))
    conn.execute(
        "UPDATE appointments SET status='cancelled', cancelled_at=datetime('now'), "
        "cancel_reason=?, pending_sheet_id=NULL WHERE id=?",
        ((body or {}).get("reason") or "整组退约", appointment_id))
    log_op(conn, "appointment_cancelled", "appointment", appointment_id,
           f"{appt['appt_no']} session={session['session_no']}")
    return appointment_json(conn, appointment_id)


def appointment_json(conn, appointment_id: int) -> dict:
    appt = _row(conn, "SELECT * FROM appointments WHERE id=?", (appointment_id,))
    if appt is None:
        raise DomainError(404, "appointment_not_found",
                          f"团体预约 {appointment_id} 不存在")
    members = member_codes(conn, appointment_id)
    arrangements = []
    for a in _rows(conn,
                   "SELECT * FROM arrangements WHERE appointment_id=? ORDER BY id",
                   (appointment_id,)):
        s = _session_row(conn, a["session_id"])
        arrangements.append({
            "arrangement_id": a["id"], "arr_no": a["arr_no"],
            "status": a["status"], "source": a["source"],
            "seat_count": a["seat_count"],
            "voided_at": a["voided_at"], "void_reason": a["void_reason"],
            "session": {"session_id": s["id"], "session_no": s["session_no"],
                        "trainer": s["trainer"],
                        "start_at": s["start_at"], "end_at": s["end_at"],
                        "capacity": s["capacity"]},
        })
    active = next((a for a in arrangements if a["status"] == "active"), None)
    pending_sheet = None
    if appt["pending_sheet_id"]:
        sh = _row(conn, "SELECT * FROM swap_sheets WHERE id=?",
                  (appt["pending_sheet_id"],))
        if sh:
            pending_sheet = {"sheet_id": sh["id"], "sheet_no": sh["sheet_no"],
                             "status": effective_sheet_status(conn, sh)}
    return {
        "appointment_id": appt["id"],
        "appt_no": appt["appt_no"],
        "leader_code": appt["leader_code"],
        "status": appt["status"],
        "member_codes": members,
        "group_size": len(members),
        "created_at": appt["created_at"],
        "cancelled_at": appt["cancelled_at"],
        "cancel_reason": appt["cancel_reason"],
        "active_arrangement": active,
        "arrangements": arrangements,
        "pending_sheet": pending_sheet,
    }


def list_appointments(conn, *, status: str | None = None,
                      session_id: int | None = None) -> list[dict]:
    where, args = [], []
    if status:
        where.append("ap.status=?")
        args.append(status)
    if session_id is not None:
        where.append("EXISTS (SELECT 1 FROM arrangements a "
                     "WHERE a.appointment_id=ap.id AND a.session_id=? "
                     "AND a.status='active')")
        args.append(session_id)
    sql = "SELECT ap.id FROM appointments ap"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ap.id"
    return [appointment_json(conn, r["id"]) for r in _rows(conn, sql, tuple(args))]


def session_roster(conn, session_id: int) -> dict:
    """Official roster: active arrangements + each group's members."""
    s = session_json(conn, session_id)
    entries = []
    for a in _rows(conn,
                   "SELECT * FROM arrangements WHERE session_id=? AND status='active' "
                   "ORDER BY id", (session_id,)):
        appt = _row(conn, "SELECT * FROM appointments WHERE id=?",
                    (a["appointment_id"],))
        entries.append({
            "arrangement_id": a["id"], "arr_no": a["arr_no"],
            "source": a["source"], "seat_count": a["seat_count"],
            "appointment_id": appt["id"], "appt_no": appt["appt_no"],
            "leader_code": appt["leader_code"],
            "member_codes": member_codes(conn, appt["id"]),
            "pending_sheet_id": appt["pending_sheet_id"],
        })
    s["roster"] = entries
    s["roster_seat_total"] = sum(e["seat_count"] for e in entries)
    return s


# ---------------------------------------------------------------------------
# Swap sheets: selection (exhaustive, deterministic) + lifecycle
# ---------------------------------------------------------------------------

def _load_swap_inputs(conn, body: dict) -> list[dict]:
    groups_raw = body.get("groups")
    if not isinstance(groups_raw, list) or not groups_raw:
        raise DomainError(400, "missing_fields",
                         "换班单需要非空 groups 数组（每组含 appointment_id 与 preferences）")
    if len(groups_raw) > MAX_SWAP_GROUPS:
        raise DomainError(400, "too_many_groups",
                          f"一张换班单至多 {MAX_SWAP_GROUPS} 组")
    seen_appt: set[int] = set()
    groups: list[dict] = []
    for idx, g in enumerate(groups_raw):
        if not isinstance(g, dict):
            raise DomainError(400, "bad_group", f"groups[{idx}] 必须是对象")
        aid = g.get("appointment_id")
        if not isinstance(aid, int):
            raise DomainError(400, "missing_fields",
                             f"groups[{idx}] 需要整数 appointment_id")
        if aid in seen_appt:
            raise DomainError(400, "duplicate_group",
                              f"预约 {aid} 在请求中重复出现")
        seen_appt.add(aid)
        appt = _row(conn, "SELECT * FROM appointments WHERE id=?", (aid,))
        if appt is None:
            raise DomainError(404, "appointment_not_found",
                              f"团体预约 {aid} 不存在")
        if appt["status"] != "booked":
            raise DomainError(409, "appointment_closed",
                              f"预约 {appt['appt_no']} 状态 {appt['status']}，不能换班")
        if appt["pending_sheet_id"]:
            raise DomainError(
                409, "appointment_already_in_swap",
                f"预约 {appt['appt_no']} 已在待确认换班单 "
                f"{appt['pending_sheet_id']} 中，同一预约最多参加一张待确认单")
        arr = _row(conn,
                   "SELECT * FROM arrangements WHERE appointment_id=? AND status='active' "
                   "ORDER BY id DESC LIMIT 1", (aid,))
        from_session = _session_row(conn, arr["session_id"])
        prefs = g.get("preferences")
        if not isinstance(prefs, list):
            raise DomainError(400, "missing_fields",
                             f"groups[{idx}] 需要 preferences 数组（可为空数组=只留原班）")
        if len(prefs) > MAX_PREFERENCES:
            raise DomainError(400, "too_many_preferences",
                              f"每组备选至多 {MAX_PREFERENCES} 场")
        seen_pref: set[int] = set()
        pref_rows = []
        graph = version_graph(conn, from_session["route_version_id"])
        route_id = graph["version"]["route_id"]
        for rank, psid in enumerate(prefs):
            if not isinstance(psid, int):
                raise DomainError(400, "bad_preference",
                                  f"groups[{idx}].preferences[{rank}] 必须是班次 id")
            if psid in seen_pref:
                raise DomainError(400, "duplicate_preference",
                                  f"groups[{idx}] 的备选班次 {psid} 重复")
            seen_pref.add(psid)
            cand = _session_row(conn, psid)
            cgraph = version_graph(conn, cand["route_version_id"])
            reasons = []
            if psid == from_session["id"]:
                reasons.append("same_as_current")
            if cgraph["version"]["route_id"] != route_id:
                reasons.append("different_route")
            now = now_utc(conn)
            if now >= cand["start_at"]:
                reasons.append("candidate_already_started")
            if reasons:
                pref_rows.append({"session_id": psid, "rank": rank,
                                  "eligible": False, "reasons": reasons})
            else:
                pref_rows.append({"session_id": psid, "rank": rank,
                                  "eligible": True, "reasons": []})
        groups.append({"appointment_id": aid, "appt": appt,
                       "arrangement": arr, "from_session": from_session,
                       "route_id": route_id,
                       "members": member_codes(conn, aid),
                       "preferences": pref_rows})
    return groups


def _preference_external_blockers(conn, groups: list[dict]) -> None:
    """Annotate each preference with blockers that hold regardless of the
    other groups in THIS sheet (member time commitments against firm
    bookings and other pending sheets).

    Capacity is deliberately NOT decided here: the same-sheet search must
    account for seats the sheet frees itself (the classic full-class mutual
    swap), so every capacity question goes through ``_select_assignment``.
    """
    for g in groups:
        for pref in g["preferences"]:
            if not pref["eligible"]:
                continue
            cand = _session_row(conn, pref["session_id"])
            clashes = _group_members_can_attend(conn, g["members"], cand)
            if clashes:
                pref["eligible"] = False
                pref["reasons"].append("member_time_conflict")
                pref["clashing_members"] = clashes


def create_swap_sheet(conn, body: dict) -> dict:
    requested_deadline = parse_utc(body.get("deadline_at"), "deadline_at")
    groups = _load_swap_inputs(conn, body)
    # 所有次序规则都以“预约登记顺序”（appointment id 即登记先后）为准，
    # 与请求体里 groups 的排列无关。
    groups.sort(key=lambda g: g["appointment_id"])
    _preference_external_blockers(conn, groups)

    # 截止 = 馆方时刻 与 所有入选候选（原班 + 备选）开课时刻的最早者。
    deadline = requested_deadline
    for g in groups:
        deadline = min(deadline, g["from_session"]["start_at"])
        for pref in g["preferences"]:
            cand = _session_row(conn, pref["session_id"])
            deadline = min(deadline, cand["start_at"])
    now = now_utc(conn)
    if deadline <= now:
        raise DomainError(
            409, "deadline_passed",
            "建单时已经截止：给定截止时刻不晚于当前服务端时间，或早于某场原班/备选开课",
            {"deadline_at": deadline, "server_now": now,
             "requested_deadline": requested_deadline})

    best = _select_assignment(conn, groups)

    # 无组可换：直接返回结果，不留待确认单。
    if best is None or best["move_count"] == 0:
        return {
            "created": False,
            "reason": "no_swap_feasible",
            "message": "没有任何组能在容量与成员时间承诺下换班，未生成待确认单",
            "server_now": now,
            "deadline_at": deadline,
            "groups": [_group_evaluation_view(g) for g in groups],
        }

    cur = conn.execute(
        """INSERT INTO swap_sheets
           (sheet_no, status, requested_deadline, deadline_at, preferences_json)
           VALUES ('', 'pending', ?, ?, ?)""",
        (requested_deadline, deadline,
         json.dumps(body.get("groups"), ensure_ascii=False)))
    sheet_id = cur.lastrowid
    conn.execute("UPDATE swap_sheets SET sheet_no=? WHERE id=?",
                 (f"SWP-{sheet_id:04d}", sheet_id))

    assignment = best["assignment"]
    for ord_i, g in enumerate(groups):
        chosen = assignment[g["appointment_id"]]
        if chosen is None:
            continue  # 留在原班的组不入待确认单
        target_id, rank = chosen
        conn.execute(
            """INSERT INTO swap_entries
               (sheet_id, appointment_id, ord, from_session_id,
                target_session_id, preference_rank)
               VALUES (?,?,?,?,?,?)""",
            (sheet_id, g["appointment_id"], ord_i,
             g["from_session"]["id"], target_id, rank))
        conn.execute(
            "UPDATE appointments SET pending_sheet_id=? WHERE id=?",
            (sheet_id, g["appointment_id"]))

    log_op(conn, "swap_sheet_created", "swap_sheet", sheet_id,
           f"SWP-{sheet_id:04d} moving={best['move_count']} "
           f"candidates={len(groups)} deadline={deadline}")
    return {"created": True, "sheet": swap_sheet_json(conn, sheet_id),
            "groups": [_group_evaluation_view(g) for g in groups]}


def _group_evaluation_view(g: dict) -> dict:
    return {
        "appointment_id": g["appointment_id"],
        "appt_no": g["appt"]["appt_no"],
        "from_session_id": g["from_session"]["id"],
        "from_session_no": g["from_session"]["session_no"],
        "group_size": len(g["members"]),
        "preferences": [
            {"rank": p["rank"], "session_id": p["session_id"],
             "eligible": p["eligible"], "reasons": p["reasons"],
             **({"clashing_members": p["clashing_members"]}
                if p.get("clashing_members") else {})}
            for p in g["preferences"]],
    }


def _select_assignment(conn, groups: list[dict]) -> dict | None:
    """Exhaustive search for the lexicographically-best complete assignment.

    Ordering (spec):
      1. maximise the number of moving groups;
      2. on ties, registration order — prefer the earlier group to move
         (lexicographic move-set vector, groups already sorted by appt id);
      3. on ties, earlier group's higher preference (lexicographic rank
         vector; stay groups are neutral).

    Capacity is a property of the *complete* assignment (a group's outflow
    only frees a seat once the whole sheet is projected), so it is checked at
    leaves.  Pairwise member-time conflicts between groups sharing members
    are pruned incrementally because they never depend on future placements.
    """
    # Options per group, in preference order; stay (None) always last.
    options: list[list[tuple[int | None, int | None]]] = []
    for g in groups:
        opts = [(p["session_id"], p["rank"]) for p in g["preferences"]
                if p["eligible"]]
        opts.append((None, None))
        options.append(opts)

    sessions = {g["from_session"]["id"]: g["from_session"] for g in groups}
    for g in groups:
        for p in g["preferences"]:
            if p["session_id"] not in sessions:
                sessions[p["session_id"]] = _session_row(conn, p["session_id"])

    members_of = {g["appointment_id"]: set(g["members"]) for g in groups}
    size_of = {g["appointment_id"]: len(g["members"]) for g in groups}
    n = len(groups)
    best: dict | None = None
    # assignment[appt_id] = (target_session_id, rank) or None
    assignment: dict[int, tuple[int | None, int | None] | None] = {}

    def key_of() -> tuple:
        moves = [1 if assignment[g["appointment_id"]] is not None else 0
                 for g in groups]
        ranks = []
        for g in groups:
            chosen = assignment[g["appointment_id"]]
            ranks.append(10 ** 6 if chosen is None else chosen[1])
        return (sum(moves), tuple(moves), tuple(ranks))

    def member_conflict(aid: int, target_id: int) -> bool:
        """Shared members must not land on overlapping sessions."""
        target_session = sessions[target_id]
        for other_aid, other_choice in assignment.items():
            shared = members_of[aid] & members_of[other_aid]
            if not shared:
                continue
            other_sid = (other_choice[0] if other_choice is not None
                         else next(gg["from_session"]["id"] for gg in groups
                                   if gg["appointment_id"] == other_aid))
            other_s = sessions[other_sid]
            if overlaps(target_session["start_at"], target_session["end_at"],
                        other_s["start_at"], other_s["end_at"]):
                return True
        return False

    def capacity_holds() -> bool:
        """Project the full sheet: firm seats + sheet net delta + external
        pending sheets' worst-case inflow must fit every touched session."""
        net: dict[int, int] = {}
        for g in groups:
            chosen = assignment[g["appointment_id"]]
            if chosen is None:
                continue
            size = size_of[g["appointment_id"]]
            fsid = g["from_session"]["id"]
            net[fsid] = net.get(fsid, 0) - size
            net[chosen[0]] = net.get(chosen[0], 0) + size
        for sid, delta in net.items():
            s = sessions[sid]
            ext = _external_worst_case_delta(conn, sid, None)
            if _firm_seats(conn, sid) + delta + ext > s["capacity"]:
                return False
        return True

    def dfs(i: int) -> None:
        nonlocal best
        if best is not None and best["key"][0] == n:
            return  # global maximum (everyone moves) already found
        if i == n:
            if not capacity_holds():
                return
            k = key_of()
            if best is None or k > best["key"]:
                best = {"key": k, "move_count": k[0],
                        "assignment": dict(assignment)}
            return
        g = groups[i]
        aid = g["appointment_id"]
        for target_id, rank in options[i]:
            if target_id is not None and member_conflict(aid, target_id):
                continue
            assignment[aid] = None if target_id is None else (target_id, rank)
            dfs(i + 1)
            del assignment[aid]

    dfs(0)
    return best


def effective_sheet_status(conn, sheet_row: dict) -> str:
    if sheet_row["status"] != "pending":
        return sheet_row["status"]
    return "pending" if now_utc(conn) < sheet_row["deadline_at"] else "expired"


def swap_sheet_json(conn, sheet_id: int) -> dict:
    sh = _row(conn, "SELECT * FROM swap_sheets WHERE id=?", (sheet_id,))
    if sh is None:
        raise DomainError(404, "swap_sheet_not_found",
                          f"换班单 {sheet_id} 不存在")
    now = now_utc(conn)
    entries = []
    accepted = 0
    rejected = 0
    for e in _rows(conn,
                   "SELECT * FROM swap_entries WHERE sheet_id=? ORDER BY ord, id",
                   (sheet_id,)):
        appt = _row(conn, "SELECT * FROM appointments WHERE id=?",
                    (e["appointment_id"],))
        fs = _session_row(conn, e["from_session_id"])
        tv = None
        if e["target_session_id"]:
            ts = _session_row(conn, e["target_session_id"])
            tv = {"session_id": ts["id"], "session_no": ts["session_no"],
                  "trainer": ts["trainer"],
                  "start_at": ts["start_at"], "end_at": ts["end_at"]}
        if e["reply"] == "accepted":
            accepted += 1
        elif e["reply"] == "rejected":
            rejected += 1
        entries.append({
            "entry_id": e["id"], "ord": e["ord"],
            "appointment_id": appt["id"], "appt_no": appt["appt_no"],
            "leader_code": appt["leader_code"],
            "member_codes": member_codes(conn, appt["id"]),
            "from_session": {"session_id": fs["id"],
                             "session_no": fs["session_no"],
                             "trainer": fs["trainer"],
                             "start_at": fs["start_at"],
                             "end_at": fs["end_at"]},
            "target_session": tv,
            "preference_rank": e["preference_rank"],
            "reply": e["reply"], "replied_at": e["replied_at"],
            "responder": e["responder"], "reply_note": e["reply_note"],
        })
    total = len(entries)
    return {
        "sheet_id": sh["id"],
        "sheet_no": sh["sheet_no"],
        "status": sh["status"],
        "effective_status": effective_sheet_status(conn, sh),
        "requested_deadline": sh["requested_deadline"],
        "deadline_at": sh["deadline_at"],
        "server_now": now,
        "expired": now >= sh["deadline_at"] and sh["status"] == "pending",
        "fail_reason": sh["fail_reason"],
        "created_at": sh["created_at"],
        "resolved_at": sh["resolved_at"],
        "preferences": json.loads(sh["preferences_json"]),
        "entries": entries,
        "progress": {"total": total, "accepted": accepted,
                     "rejected": rejected,
                     "pending": total - accepted - rejected,
                     "all_accepted": total > 0 and accepted == total},
    }


def list_swap_sheets(conn, *, status: str | None = None) -> list[dict]:
    sql = "SELECT id FROM swap_sheets"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id"
    return [swap_sheet_json(conn, r["id"]) for r in _rows(conn, sql, tuple(args))]


def reply_swap_sheet(conn, sheet_id: int, appointment_id: int, body: dict) -> dict:
    decision = body.get("decision")
    if decision not in ("accepted", "rejected"):
        raise DomainError(400, "bad_result",
                          "decision 必须是 accepted 或 rejected")
    sh = _row(conn, "SELECT * FROM swap_sheets WHERE id=?", (sheet_id,))
    if sh is None:
        raise DomainError(404, "swap_sheet_not_found",
                          f"换班单 {sheet_id} 不存在")

    entry = _row(conn,
                 "SELECT * FROM swap_entries WHERE sheet_id=? AND appointment_id=?",
                 (sheet_id, appointment_id))
    if entry is None:
        raise DomainError(
            404, "entry_not_found",
            f"预约 {appointment_id} 不在换班单 {sh['sheet_no']} 的入选组内"
            "（留在原班的组无需答复）")

    # 答复一经受理便不能更改：即使并发重送在单子已生效/失效后到达，也取回
    # 已受理结果（旧单答复不会作用于后续换班，因为单子已终结）。
    if entry["reply"] is not None:
        return {"duplicated": True, "sheet": swap_sheet_json(conn, sheet_id),
                "accepted_reply": {"decision": entry["reply"],
                                   "replied_at": entry["replied_at"],
                                   "responder": entry["responder"]}}

    if sh["status"] != "pending":
        raise DomainError(409, "swap_sheet_closed",
                          f"换班单已结束（{sh['status']}），不再受理答复",
                          {"sheet": swap_sheet_json(conn, sheet_id)})
    now = now_utc(conn)
    if now >= sh["deadline_at"]:
        _fail_sheet(conn, sh, "expired",
                    f"已到截止时刻 {sh['deadline_at']}，整张换班单失效", now=now)
        raise DomainError(409, "swap_deadline_passed",
                          "已过截止时刻，换班单失效，其他组留在原班",
                          {"sheet": swap_sheet_json(conn, sheet_id)})

    conn.execute(
        "UPDATE swap_entries SET reply=?, replied_at=datetime('now'), "
        "responder=?, reply_note=? WHERE id=?",
        (decision, body.get("responder"), body.get("note"), entry["id"]))
    log_op(conn, "swap_reply", "swap_sheet", sheet_id,
           f"{sh['sheet_no']} appt={appointment_id} decision={decision}")

    if decision == "rejected":
        # 任一组拒绝 -> 整张失效，其他组留在原班。
        _fail_sheet(conn, sh, "rejected",
                    f"组 {entry['appointment_id']} 拒绝换班，整张换班单失效")
        return {"duplicated": False, "outcome": "sheet_failed",
                "sheet": swap_sheet_json(conn, sheet_id)}

    # 接受：若这是最后一组，重新校验后一起改班。
    pending_left = conn.execute(
        "SELECT COUNT(*) AS n FROM swap_entries WHERE sheet_id=? AND reply IS NULL",
        (sheet_id,)).fetchone()["n"]
    if pending_left > 0:
        return {"duplicated": False, "outcome": "awaiting_others",
                "sheet": swap_sheet_json(conn, sheet_id)}

    return {"duplicated": False, "outcome": "effective",
            "sheet": _apply_swap_sheet(conn, sh)}


def _apply_swap_sheet(conn, sh: dict) -> dict:
    """All selected groups accepted in time: move everyone atomically."""
    now = now_utc(conn)
    if now >= sh["deadline_at"]:  # defensive; sweep/reply normally catch this
        _fail_sheet(conn, sh, "expired", "截止时刻已过", now=now)
        raise DomainError(409, "swap_deadline_passed",
                          "已过截止时刻，换班单失效")
    entries = _rows(conn,
                    "SELECT * FROM swap_entries WHERE sheet_id=? ORDER BY ord, id",
                    (sh["id"],))
    # Defensive re-check using the same full net-delta projection as
    # selection: this sheet's outflows free seats for its own inflows, and
    # every OTHER pending sheet may independently take effect.
    net: dict[int, int] = {}
    for e in entries:
        if e["target_session_id"] is None:
            continue
        size = _row(conn,
                    "SELECT seat_count FROM arrangements WHERE appointment_id=? "
                    "AND status='active' ORDER BY id DESC LIMIT 1",
                    (e["appointment_id"],))["seat_count"]
        net[e["from_session_id"]] = net.get(e["from_session_id"], 0) - size
        net[e["target_session_id"]] = net.get(e["target_session_id"], 0) + size
    for sid, delta in net.items():
        s = _session_row(conn, sid)
        ext = _external_worst_case_delta(conn, sid, ignore_sheet_id=sh["id"])
        if _firm_seats(conn, sid) + delta + ext > s["capacity"]:
            _fail_sheet(conn, sh, "capacity_conflict",
                        "生效前复核发现目标班次容量无法兑现", now=now)
            raise DomainError(409, "session_full",
                              "目标班次容量不足，换班单失效且各组留在原班")

    for e in entries:
        if e["target_session_id"] is None:
            continue
        appt = _row(conn, "SELECT * FROM appointments WHERE id=?",
                    (e["appointment_id"],))
        old = _row(
            conn,
            "SELECT * FROM arrangements WHERE appointment_id=? AND status='active' "
            "ORDER BY id DESC LIMIT 1", (e["appointment_id"],))
        members = member_codes(conn, e["appointment_id"])
        target = _session_row(conn, e["target_session_id"])
        # 旧安排编号作废（即使以后换回原班也不能复用）。
        conn.execute(
            "UPDATE arrangements SET status='void', voided_at=datetime('now'), "
            "void_reason=?, swap_sheet_id=? WHERE id=?",
            (f"swap {sh['sheet_no']} -> {target['session_no']}",
             sh["id"], old["id"]))
        cur = conn.execute(
            """INSERT INTO arrangements
               (arr_no, appointment_id, session_id, seat_count, status, source,
                swap_sheet_id)
               VALUES ('',?,?,?, 'active', 'swap', ?)""",
            (e["appointment_id"], target["id"], len(members), sh["id"]))
        new_id = cur.lastrowid
        conn.execute("UPDATE arrangements SET arr_no=? WHERE id=?",
                     (f"ARR-{new_id:04d}", new_id))
        log_op(conn, "group_swapped", "arrangement", new_id,
               f"{appt['appt_no']} {old['arr_no']}->ARR-{new_id:04d} "
               f"sheet={sh['sheet_no']}")

    conn.execute(
        "UPDATE swap_sheets SET status='effective', resolved_at=datetime('now') "
        "WHERE id=?", (sh["id"],))
    conn.execute(
        "UPDATE appointments SET pending_sheet_id=NULL "
        "WHERE pending_sheet_id=?", (sh["id"],))
    log_op(conn, "swap_sheet_effective", "swap_sheet", sh["id"],
           f"{sh['sheet_no']} groups={len(entries)}")
    return swap_sheet_json(conn, sh["id"])


# ---------------------------------------------------------------------------
# Check-in (按名单签到 -> 走现有训练开单检查)
# ---------------------------------------------------------------------------

def checkin(conn, body: dict) -> dict:
    arr_no = body.get("arrangement_no")
    arr_id = body.get("arrangement_id")
    if arr_id is None and not arr_no:
        raise DomainError(400, "missing_fields",
                         "签到需要 arrangement_no（或 arrangement_id）")
    if arr_id is None:
        row = _row(conn, "SELECT * FROM arrangements WHERE arr_no=?", (arr_no,))
        if row is None:
            raise DomainError(404, "arrangement_not_found",
                              f"安排编号 {arr_no} 不存在")
        arr = row
    else:
        row = _row(conn, "SELECT * FROM arrangements WHERE id=?", (arr_id,))
        if row is None:
            raise DomainError(404, "arrangement_not_found",
                              f"安排 {arr_id} 不存在")
        arr = row
    if arr["status"] != "active":
        raise DomainError(
            409, "arrangement_void",
            f"安排 {arr['arr_no']} 已作废（换班后旧编号永久失效，"
            "请使用当前正式安排编号）")
    member = (body.get("member_code") or "").strip()
    if not member:
        raise DomainError(400, "missing_fields", "签到需要 member_code")

    appt = _row(conn, "SELECT * FROM appointments WHERE id=?",
                (arr["appointment_id"],))
    if appt is None or appt["status"] != "booked":
        raise DomainError(409, "appointment_closed",
                          "该安排对应的团体预约已不在有效状态")
    if not _row(conn,
                "SELECT 1 FROM appointment_members WHERE appointment_id=? AND member_code=?",
                (appt["id"], member)):
        raise DomainError(404, "member_not_in_roster",
                          f"成员 {member} 不在预约 {appt['appt_no']} 的名单内")

    session = _session_row(conn, arr["session_id"])
    now = now_utc(conn)
    if now < session["start_at"]:
        raise DomainError(409, "not_checkin_window",
                          "班次尚未开始，不能签到",
                          {"session_start_at": session["start_at"],
                           "server_now": now})
    if now >= session["end_at"]:
        raise DomainError(409, "not_checkin_window",
                          "班次已经结束，不能签到",
                          {"session_end_at": session["end_at"],
                           "server_now": now})

    # 重复办理已成功的签到：取回原训练单（付费班同时取回原扣课回执）。
    existing = _row(conn,
                    "SELECT * FROM checkins WHERE arrangement_id=? AND member_code=?",
                    (arr["id"], member))
    if existing is not None:
        from .domain import order_json
        order = conn.execute("SELECT * FROM orders WHERE id=?",
                             (existing["order_id"],)).fetchone()
        result = {"duplicated": True,
                  "checkin": _checkin_json(conn, existing["id"]),
                  "order": order_json(conn, order)}
        if session["is_paid"]:
            from . import coursepack
            result["debit"] = coursepack.debit_for_checkin_row(conn, existing["id"])
        return result

    # 付费班：签到请求必须指定家庭账户，成功签到即扣该账户一课时。
    family = None
    if session["is_paid"]:
        fam_code = body.get("family_account")
        fam_code = fam_code.strip() if isinstance(fam_code, str) else ""
        if not fam_code:
            raise DomainError(400, "missing_fields",
                              "付费班签到需要 family_account（家庭账户编号）")
        from . import coursepack
        family = coursepack.family_row(conn, fam_code)

    # 按该班线路版本与教练走现有训练开单检查（无离场路径则不发单，可稍后再试）。
    order_payload = create_order(conn, {
        "route_version_id": session["route_version_id"],
        "climber_code": member,
        "trainer": session["trainer"],
    })
    order_id = order_payload["order_id"]
    cur = conn.execute(
        """INSERT INTO checkins
           (checkin_no, arrangement_id, session_id, member_code, order_id)
           VALUES ('',?,?,?,?)""",
        (arr["id"], session["id"], member, order_id))
    cid = cur.lastrowid
    conn.execute("UPDATE checkins SET checkin_no=? WHERE id=?",
                 (f"CHK-{cid:04d}", cid))
    log_op(conn, "checkin", "checkin", cid,
           f"CHK-{cid:04d} arr={arr['arr_no']} member={member} order={order_id}")
    result = {"duplicated": False,
              "checkin": _checkin_json(conn, cid),
              "order": order_payload}
    if session["is_paid"]:
        # 扣课、签到、发训练单在同一事务内：无可承担课时时整体回滚，可再试。
        # 承担资格按“该班线路 + 服务端首次办成签到的时刻”判定。
        from . import coursepack
        graph = version_graph(conn, session["route_version_id"])
        result["debit"] = coursepack.debit_for_checkin(
            conn, checkin_id=cid, family_id=family["id"],
            member_code=member, route_id=graph["version"]["route_id"])
    return result


def _checkin_json(conn, checkin_id: int) -> dict:
    r = _row(conn, "SELECT * FROM checkins WHERE id=?", (checkin_id,))
    s = _session_row(conn, r["session_id"])
    a = _row(conn, "SELECT * FROM arrangements WHERE id=?", (r["arrangement_id"],))
    return {
        "checkin_id": r["id"], "checkin_no": r["checkin_no"],
        "arrangement_id": r["arrangement_id"], "arr_no": a["arr_no"],
        "session_id": r["session_id"], "session_no": s["session_no"],
        "member_code": r["member_code"], "order_id": r["order_id"],
        "created_at": r["created_at"],
    }


def list_checkins(conn, *, session_id: int | None = None,
                  arrangement_id: int | None = None) -> list[dict]:
    where, args = [], []
    if session_id is not None:
        where.append("session_id=?")
        args.append(session_id)
    if arrangement_id is not None:
        where.append("arrangement_id=?")
        args.append(arrangement_id)
    sql = "SELECT id FROM checkins"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id"
    return [_checkin_json(conn, r["id"]) for r in _rows(conn, sql, tuple(args))]
