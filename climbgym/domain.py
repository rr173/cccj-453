"""Domain logic: route graphs, hold usability, order lifecycle, batch gates.

The rules implemented here map directly to the specification:

* A transition is available only when every required hole has a **current**
  installation whose latest inspection passed and which has no active fault.
* An order is pinned to one immutable route version at creation.
* A step may be claimed only when BOTH outcomes keep an exit path:
  - arrived  -> from the destination platform;
  - stayed   -> from the original platform with this transition forbidden
                (a failed transition can never be retried by that order).
* A batch modification is confirmable only when every open order still has a
  complete exit path under the projected (post-batch) world.  Pending steps
  additionally require their exact snapshot installations to survive and be
  usable, with exit checks from both candidate platforms (the original side
  treats the pending step as failed).  Batch-new installations are never
  counted as usable (they need their own inspection).
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

from .db import log_op


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 details: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _rows(conn, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _row(conn, sql: str, args: tuple = ()) -> dict | None:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def platforms_map(conn) -> dict[int, dict]:
    return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM platforms")}


def holes_map(conn) -> dict[int, dict]:
    return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM holes")}


def platform_view(pmap: dict[int, dict], pid: int | None) -> dict | None:
    if pid is None:
        return None
    p = pmap.get(pid)
    return {"platform_id": pid,
            "code": p["code"] if p else None,
            "name": p["name"] if p else None,
            "wall_id": p["wall_id"] if p else None}


# ---------------------------------------------------------------------------
# Installations / usability
# ---------------------------------------------------------------------------

_INSTALL_SELECT = """
SELECT i.*, h.code AS hole_code, h.wall_id AS hole_wall_id, w.name AS wall_name,
       (SELECT r.result FROM inspections r
          WHERE r.installation_id = i.id ORDER BY r.id DESC LIMIT 1) AS latest_inspection,
       (SELECT COUNT(*) FROM faults f
          WHERE f.installation_id = i.id AND f.resolved_at IS NULL) AS active_fault_count
FROM installations i
JOIN holes h ON h.id = i.hole_id
JOIN walls w ON w.id = i.wall_id
"""


def current_install_rows(conn):
    return [dict(r) for r in conn.execute(
        _INSTALL_SELECT + " WHERE i.removed_at IS NULL ORDER BY i.id").fetchall()]


def install_is_usable(inst) -> bool:
    """Current installation + latest inspection pass + no active fault."""
    if inst is None:
        return False
    if inst["removed_at"] is not None:
        return False
    if inst["latest_inspection"] != "pass":
        return False
    if int(inst["active_fault_count"] or 0) > 0:
        return False
    return True


def install_unusable_reason(inst) -> str | None:
    if inst is None:
        return "installation_missing"
    if inst["removed_at"] is not None:
        return "installation_removed"
    if int(inst["active_fault_count"] or 0) > 0:
        return "active_fault"
    if inst["latest_inspection"] is None:
        return "not_inspected"
    if inst["latest_inspection"] != "pass":
        return "latest_inspection_failed"
    return None


def current_world(conn) -> dict:
    """Snapshot of the current usable-hole map."""
    rows = current_install_rows(conn)
    inst_by_hole = {r["hole_id"]: r for r in rows}
    inst_by_id = {r["id"]: r for r in rows}
    hole_ok = {hid: install_is_usable(r) for hid, r in inst_by_hole.items()}
    return {"inst_by_hole": inst_by_hole,
            "inst_by_id": inst_by_id,
            "hole_ok": hole_ok}


def installation_view(conn, iid: int) -> dict:
    r = conn.execute(_INSTALL_SELECT + " WHERE i.id = ?", (iid,)).fetchone()
    if r is None:
        raise DomainError(404, "installation_not_found", f"安装 {iid} 不存在")
    d = dict(r)
    d["usable"] = install_is_usable(d)
    d["unusable_reason"] = install_unusable_reason(d)
    d["inspections"] = _rows(
        conn,
        "SELECT * FROM inspections WHERE installation_id=? ORDER BY id",
        (iid,))
    d["active_faults"] = _rows(
        conn,
        "SELECT * FROM faults WHERE installation_id=? AND resolved_at IS NULL ORDER BY id",
        (iid,))
    return d


def list_installations(conn, current_only: bool = False,
                       hole_id: int | None = None) -> list[dict]:
    sql = _INSTALL_SELECT
    where = []
    args: list = []
    if current_only:
        where.append("i.removed_at IS NULL")
    if hole_id is not None:
        where.append("i.hole_id = ?")
        args.append(hole_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY i.id"
    out = []
    for r in conn.execute(sql, args).fetchall():
        d = dict(r)
        d["usable"] = install_is_usable(d)
        d["unusable_reason"] = install_unusable_reason(d)
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Route version graph + path search
# ---------------------------------------------------------------------------

def version_graph(conn, version_id: int) -> dict:
    v = conn.execute(
        """
        SELECT rv.*, r.id AS route_id, r.code AS route_code, r.name AS route_name,
               r.wall_id AS wall_id, w.code AS wall_code, w.name AS wall_name
        FROM route_versions rv
        JOIN routes r ON r.id = rv.route_id
        JOIN walls w ON w.id = r.wall_id
        WHERE rv.id = ?
        """, (version_id,)).fetchone()
    if v is None:
        raise DomainError(404, "version_not_found",
                          f"线路版本 {version_id} 不存在")
    entry = conn.execute(
        "SELECT platform_id FROM route_version_entries WHERE version_id=?",
        (version_id,)).fetchone()
    exits = [r["platform_id"] for r in conn.execute(
        "SELECT platform_id FROM route_version_exits WHERE version_id=? ORDER BY platform_id",
        (version_id,))]
    transitions = []
    for t in conn.execute(
            "SELECT * FROM transitions WHERE version_id=? ORDER BY ord, id",
            (version_id,)).fetchall():
        hole_ids = [r["hole_id"] for r in conn.execute(
            "SELECT hole_id FROM transition_holes WHERE transition_id=? ORDER BY ord, hole_id",
            (t["id"],))]
        transitions.append({**dict(t), "hole_ids": hole_ids})
    return {"version": dict(v),
            "entry_platform_id": entry["platform_id"] if entry else None,
            "exit_platform_ids": exits,
            "transitions": transitions}


def find_exit_path(transitions: list[dict], hole_ok: dict[int, bool],
                   start: int, exits: list[int],
                   forbidden: set[int] | frozenset[int] = ()) -> dict | None:
    """BFS for a path from ``start`` to any exit.

    A transition is traversable iff it is not forbidden and every required
    hole currently resolves to a usable installation.  Returns
    ``{"platform_ids": [...], "transition_ids": [...]}`` or None.
    """
    forbidden = set(forbidden)
    exit_set = set(exits)
    if start in exit_set:
        return {"platform_ids": [start], "transition_ids": []}

    adj: dict[int, list[dict]] = {}
    for t in transitions:
        if t["id"] in forbidden:
            continue
        if any(not hole_ok.get(hid, False) for hid in t["hole_ids"]):
            continue
        adj.setdefault(t["from_platform_id"], []).append(t)

    # prev[pid] = (previous_pid, transition_used)
    prev: dict[int, tuple[int | None, dict | None]] = {start: (None, None)}
    queue = deque([start])
    while queue:
        p = queue.popleft()
        for t in adj.get(p, []):
            q = t["to_platform_id"]
            if q in prev:
                continue
            prev[q] = (p, t)
            if q in exit_set:
                pids = [q]
                tids = []
                cur = q
                while prev[cur][0] is not None:
                    pp, tr = prev[cur]
                    tids.append(tr["id"])  # type: ignore[union-attr]
                    pids.append(pp)
                    cur = pp
                tids.reverse()
                pids.reverse()
                return {"platform_ids": pids, "transition_ids": tids}
            queue.append(q)
    return None


def path_view(conn, path: dict | None) -> dict | None:
    if path is None:
        return None
    pmap = platforms_map(conn)
    tmap = {t["id"]: t for t in conn.execute("SELECT * FROM transitions")}
    return {
        "platforms": [platform_view(pmap, pid) for pid in path["platform_ids"]],
        "transitions": [
            {"transition_id": tid,
             "code": tmap[tid]["code"] if tid in tmap else None}
            for tid in path["transition_ids"]
        ],
    }


# ---------------------------------------------------------------------------
# Instruction / order serializers and assessment
# ---------------------------------------------------------------------------

def instruction_json(conn, iid: int) -> dict:
    ins = conn.execute("SELECT * FROM instructions WHERE id=?", (iid,)).fetchone()
    if ins is None:
        raise DomainError(404, "instruction_not_found", f"指令 {iid} 不存在")
    pmap = platforms_map(conn)
    holds = []
    for r in conn.execute(
            """
            SELECT ih.ord, ih.hole_id, ih.installation_id,
                   h.code AS hole_code, i.hold_code
            FROM instruction_holds ih
            JOIN holes h ON h.id = ih.hole_id
            JOIN installations i ON i.id = ih.installation_id
            WHERE ih.instruction_id = ? ORDER BY ih.ord
            """, (iid,)).fetchall():
        holds.append({"ord": r["ord"], "hole_id": r["hole_id"],
                      "hole_code": r["hole_code"],
                      "installation_id": r["installation_id"],
                      "hold_code": r["hold_code"]})
    rep = conn.execute("SELECT * FROM reports WHERE instruction_id=?",
                       (iid,)).fetchone()
    return {
        "instruction_id": ins["id"],
        "instr_no": ins["instr_no"],
        "order_id": ins["order_id"],
        "transition_id": ins["transition_id"],
        "from_platform": platform_view(pmap, ins["from_platform_id"]),
        "to_platform": platform_view(pmap, ins["to_platform_id"]),
        "status": ins["status"],
        "created_at": ins["created_at"],
        "reported_at": ins["reported_at"],
        "report_result": ins["report_result"],
        "holds": holds,
        "report": dict(rep) if rep else None,
    }


def assess_order(conn, order, *,
                 graph: dict | None = None, world: dict | None = None) -> dict:
    """Compute whether an open order needs on-site assistance right now.

    Possible positions:
      * pending step -> {original, destination} (report not yet accepted);
      * otherwise     -> the last confirmed position.

    Assistance is flagged when a pending instruction's exact installations
    became unusable, or when some still-possible position has no exit path.
    """
    if order is None:
        return {"assistance": False, "reasons": [], "positions": []}
    if order["status"] != "active":
        return {"assistance": False, "reasons": [], "positions": []}
    if graph is None:
        graph = version_graph(conn, order["route_version_id"])
    if world is None:
        world = current_world(conn)
    pmap = platforms_map(conn)
    failed = {r["transition_id"] for r in conn.execute(
        "SELECT transition_id FROM order_failed_transitions WHERE order_id=?",
        (order["id"],)).fetchall()}

    reasons: list[dict] = []
    positions: list[dict] = []
    pending_id = order["pending_instruction_id"]

    if pending_id:
        ins = conn.execute("SELECT * FROM instructions WHERE id=?",
                           (pending_id,)).fetchone()
        bad_installs = []
        for h in conn.execute(
                "SELECT * FROM instruction_holds WHERE instruction_id=? ORDER BY ord",
                (pending_id,)).fetchall():
            inst = world["inst_by_id"].get(h["installation_id"])
            if not install_is_usable(inst):
                real = conn.execute(
                    _INSTALL_SELECT + " WHERE i.id=?",
                    (h["installation_id"],)).fetchone()
                bad_installs.append({
                    "installation_id": h["installation_id"],
                    "hole_id": h["hole_id"],
                    "reason": install_unusable_reason(
                        dict(real) if real else None) or "not_usable",
                })
        if bad_installs:
            reasons.append({
                "code": "pending_installation_unusable",
                "message": "未决指令列出的具体岩点安装已失效或不再可用",
                "installations": bad_installs})

        specs = [
            (ins["from_platform_id"], "original", {ins["transition_id"]}),
            (ins["to_platform_id"], "destination", set()),
        ]
        for pid, role, extra_forbid in specs:
            path = find_exit_path(
                graph["transitions"], world["hole_ok"], pid,
                graph["exit_platform_ids"], failed | extra_forbid)
            positions.append({
                **platform_view(pmap, pid),
                "role": role,
                "has_exit_path": path is not None,
                "exit_path": path_view(conn, path)})
            if path is None:
                label = "原台（按这一步没走成计算）" if role == "original" \
                    else "目的台"
                reasons.append({
                    "code": "no_exit_path",
                    "message": f"仍可能的位置{label}已无可用离场路径",
                    "platform_id": pid, "position_role": role})
    else:
        path = find_exit_path(
            graph["transitions"], world["hole_ok"], order["position_id"],
            graph["exit_platform_ids"], failed)
        positions.append({
            **platform_view(pmap, order["position_id"]),
            "role": "confirmed",
            "has_exit_path": path is not None,
            "exit_path": path_view(conn, path)})
        if path is None:
            reasons.append({
                "code": "no_exit_path",
                "message": "当前确认位置已无可用离场路径",
                "platform_id": order["position_id"],
                "position_role": "confirmed"})

    return {"assistance": bool(reasons), "reasons": reasons,
            "positions": positions}


def order_json(conn, order_row) -> dict:
    o = dict(order_row)
    graph = version_graph(conn, o["route_version_id"])
    pmap = platforms_map(conn)
    assess = assess_order(conn, o, graph=graph)
    pending = instruction_json(conn, o["pending_instruction_id"]) \
        if o.get("pending_instruction_id") else None
    failed_ids = [r["transition_id"] for r in conn.execute(
        "SELECT transition_id FROM order_failed_transitions WHERE order_id=? ORDER BY transition_id",
        (o["id"],)).fetchall()]
    reports = _rows(conn, """
        SELECT r.*, i.instr_no FROM reports r
        JOIN instructions i ON i.id = r.instruction_id
        WHERE i.order_id=? ORDER BY r.id
    """, (o["id"],))
    return {
        "order_id": o["id"],
        "order_no": o["order_no"],
        "climber_code": o["climber_code"],
        "trainer": o["trainer"],
        "status": o["status"],
        "route": {
            "route_id": graph["version"]["route_id"],
            "route_code": graph["version"]["route_code"],
            "route_name": graph["version"]["route_name"],
            "wall_id": graph["version"]["wall_id"],
            "wall_code": graph["version"]["wall_code"],
            "wall_name": graph["version"]["wall_name"],
            "version_id": graph["version"]["id"],
            "version_no": graph["version"]["version_no"],
        },
        "entry_platform": platform_view(pmap, graph["entry_platform_id"]),
        "exit_platforms": [platform_view(pmap, pid)
                           for pid in graph["exit_platform_ids"]],
        "position": platform_view(pmap, o["position_id"]),
        "possible_positions": assess["positions"],
        "failed_transition_ids": failed_ids,
        "pending_instruction": pending,
        "assistance_required": assess["assistance"],
        "assistance_reasons": assess["reasons"],
        "reports": reports,
        "created_at": o["created_at"],
        "completed_at": o["completed_at"],
        "cancel_reason": o["cancel_reason"],
    }


def next_transitions(conn, oid: int) -> dict:
    o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if o is None:
        raise DomainError(404, "order_not_found", f"训练单 {oid} 不存在")
    graph = version_graph(conn, o["route_version_id"])
    world = current_world(conn)
    pmap = platforms_map(conn)
    hmap = holes_map(conn)
    failed = {r["transition_id"] for r in conn.execute(
        "SELECT transition_id FROM order_failed_transitions WHERE order_id=?",
        (oid,)).fetchall()}
    assess = assess_order(conn, o, graph=graph, world=world)

    items = []
    for t in graph["transitions"]:
        if t["from_platform_id"] != o["position_id"]:
            continue
        hole_views = []
        usable = True
        for hid in t["hole_ids"]:
            inst = world["inst_by_hole"].get(hid)
            ok = install_is_usable(inst)
            usable = usable and ok
            hole_views.append({
                "hole_id": hid,
                "hole_code": hmap.get(hid, {}).get("code"),
                "installation_id": inst["id"] if inst else None,
                "hold_code": inst["hold_code"] if inst else None,
                "usable": ok,
                "reason": None if ok else install_unusable_reason(inst),
            })
        failed_flag = t["id"] in failed
        safety = None
        if o["status"] == "active" and not o["pending_instruction_id"]:
            success_path = find_exit_path(
                graph["transitions"], world["hole_ok"],
                t["to_platform_id"], graph["exit_platform_ids"], failed)
            failure_path = find_exit_path(
                graph["transitions"], world["hole_ok"],
                t["from_platform_id"], graph["exit_platform_ids"],
                failed | {t["id"]})
            safety = {
                "safe_to_claim": success_path is not None and failure_path is not None,
                "success_outcome_path": path_view(conn, success_path),
                "failure_outcome_path": path_view(conn, failure_path),
            }
        claimable = (
            o["status"] == "active"
            and not o["pending_instruction_id"]
            and not assess["assistance"]
            and usable
            and not failed_flag
            and (safety is None or safety["safe_to_claim"])
        )
        block_reason = None
        if o["status"] != "active":
            block_reason = "order_closed"
        elif o["pending_instruction_id"]:
            block_reason = "step_pending"
        elif assess["assistance"]:
            block_reason = "assistance_required"
        elif failed_flag:
            block_reason = "transition_failed_for_order"
        elif not usable:
            block_reason = "transition_unavailable"
        elif safety is not None and not safety["safe_to_claim"]:
            block_reason = "claim_unsafe"
        items.append({
            "transition_id": t["id"],
            "code": t["code"],
            "ord": t["ord"],
            "to_platform": platform_view(pmap, t["to_platform_id"]),
            "required_holes": hole_views,
            "currently_usable": usable,
            "failed_for_order": failed_flag,
            "claim_safety": safety,
            "claimable": claimable,
            "block_reason": block_reason,
        })
    return {
        "order_id": oid,
        "order_no": o["order_no"],
        "status": o["status"],
        "position": platform_view(pmap, o["position_id"]),
        "pending_instruction_id": o["pending_instruction_id"],
        "assistance_required": assess["assistance"],
        "assistance_reasons": assess["reasons"],
        "transitions": items,
    }


# ---------------------------------------------------------------------------
# Setup: walls / platforms / holes / routes
# ---------------------------------------------------------------------------

def create_wall(conn, body: dict) -> dict:
    code = (body.get("code") or "").strip()
    name = (body.get("name") or "").strip()
    if not code or not name:
        raise DomainError(400, "missing_fields", "wall 需要 code 和 name")
    try:
        cur = conn.execute("INSERT INTO walls (code, name) VALUES (?,?)",
                           (code, name))
    except Exception as e:  # unique violation
        raise DomainError(409, "wall_exists", f"墙面编号 {code} 已存在") from e
    wid = cur.lastrowid
    log_op(conn, "wall_created", "wall", wid, code)
    return wall_json(conn, wid)


def add_platform(conn, wid: int, body: dict) -> dict:
    if not _row(conn, "SELECT id FROM walls WHERE id=?", (wid,)):
        raise DomainError(404, "wall_not_found", f"墙面 {wid} 不存在")
    code = (body.get("code") or "").strip()
    if not code:
        raise DomainError(400, "missing_fields", "落脚台需要 code")
    try:
        cur = conn.execute(
            "INSERT INTO platforms (wall_id, code, name) VALUES (?,?,?)",
            (wid, code, body.get("name")))
    except Exception as e:
        raise DomainError(409, "platform_exists",
                          f"墙面 {wid} 上已有落脚台编号 {code}") from e
    pid = cur.lastrowid
    log_op(conn, "platform_added", "platform", pid, f"wall={wid} code={code}")
    return _row(conn, "SELECT * FROM platforms WHERE id=?", (pid,))


def add_hole(conn, wid: int, body: dict) -> dict:
    if not _row(conn, "SELECT id FROM walls WHERE id=?", (wid,)):
        raise DomainError(404, "wall_not_found", f"墙面 {wid} 不存在")
    code = (body.get("code") or "").strip()
    if not code:
        raise DomainError(400, "missing_fields", "孔位需要 code")
    try:
        cur = conn.execute(
            "INSERT INTO holes (wall_id, code, name) VALUES (?,?,?)",
            (wid, code, body.get("name")))
    except Exception as e:
        raise DomainError(409, "hole_exists",
                          f"墙面 {wid} 上已有孔位编号 {code}") from e
    hid = cur.lastrowid
    log_op(conn, "hole_added", "hole", hid, f"wall={wid} code={code}")
    return hole_json(conn, hid)


def hole_json(conn, hid: int) -> dict:
    h = _row(conn, "SELECT * FROM holes WHERE id=?", (hid,))
    if h is None:
        raise DomainError(404, "hole_not_found", f"孔位 {hid} 不存在")
    cur_inst = conn.execute(
        _INSTALL_SELECT + " WHERE i.hole_id=? AND i.removed_at IS NULL",
        (hid,)).fetchone()
    h["current_installation"] = dict(cur_inst) if cur_inst else None
    if h["current_installation"]:
        h["current_installation"]["usable"] = install_is_usable(
            h["current_installation"])
    return h


def wall_json(conn, wid: int) -> dict:
    w = _row(conn, "SELECT * FROM walls WHERE id=?", (wid,))
    if w is None:
        raise DomainError(404, "wall_not_found", f"墙面 {wid} 不存在")
    w["platforms"] = _rows(
        conn, "SELECT * FROM platforms WHERE wall_id=? ORDER BY id", (wid,))
    holes = []
    for h in _rows(conn, "SELECT * FROM holes WHERE wall_id=? ORDER BY id", (wid,)):
        hj = hole_json(conn, h["id"])
        holes.append(hj)
    w["holes"] = holes
    w["routes"] = _rows(conn, "SELECT * FROM routes WHERE wall_id=? ORDER BY id", (wid,))
    return w


def _build_version(conn, route: dict, body: dict) -> int:
    wall_id = route["wall_id"]
    entry_id = body.get("entry_platform_id")
    exit_ids = body.get("exit_platform_ids") or []
    trans_defs = body.get("transitions") or []
    if not entry_id:
        raise DomainError(400, "missing_fields", "线路版本需要 entry_platform_id")
    if not exit_ids:
        raise DomainError(400, "missing_fields", "至少需要一个 exit_platform_id")
    if not trans_defs:
        raise DomainError(400, "missing_fields", "至少需要一条过渡 transitions")

    p = _row(conn, "SELECT * FROM platforms WHERE id=?", (entry_id,))
    if not p or p["wall_id"] != wall_id:
        raise DomainError(400, "bad_platform", "入口落脚台不属于该墙面")
    for pid in exit_ids:
        p = _row(conn, "SELECT * FROM platforms WHERE id=?", (pid,))
        if not p or p["wall_id"] != wall_id:
            raise DomainError(400, "bad_platform",
                              f"出口落脚台 {pid} 不属于该墙面")
    if entry_id in exit_ids:
        raise DomainError(400, "entry_is_exit",
                          "入口不能同时是出口（开单即到出口会绕过到达确认）")

    next_no = conn.execute(
        "SELECT COALESCE(MAX(version_no),0)+1 FROM route_versions WHERE route_id=?",
        (route["id"],)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO route_versions (route_id, version_no, note) VALUES (?,?,?)",
        (route["id"], next_no, body.get("note")))
    vid = cur.lastrowid
    conn.execute(
        "INSERT INTO route_version_entries (version_id, platform_id) VALUES (?,?)",
        (vid, entry_id))
    for pid in dict.fromkeys(exit_ids):
        conn.execute(
            "INSERT INTO route_version_exits (version_id, platform_id) VALUES (?,?)",
            (vid, pid))

    used_codes = set()
    for idx, td in enumerate(trans_defs):
        if not isinstance(td, dict):
            raise DomainError(400, "bad_transition", "transitions 项必须是对象")
        fp = td.get("from_platform_id")
        tp = td.get("to_platform_id")
        pf = _row(conn, "SELECT * FROM platforms WHERE id=?", (fp,))
        pt = _row(conn, "SELECT * FROM platforms WHERE id=?", (tp,))
        if not pf or pf["wall_id"] != wall_id or not pt or pt["wall_id"] != wall_id:
            raise DomainError(400, "bad_platform",
                              f"过渡 #{idx + 1} 的落脚台不属于该墙面")
        if fp == tp:
            raise DomainError(400, "self_loop",
                              f"过渡 #{idx + 1} 不能从同一台到同一台")
        hole_ids = td.get("hole_ids") or []
        for hid in hole_ids:
            h = _row(conn, "SELECT * FROM holes WHERE id=?", (hid,))
            if not h or h["wall_id"] != wall_id:
                raise DomainError(400, "bad_hole",
                                  f"过渡 #{idx + 1} 引用的孔位 {hid} 不属于该墙面")
        code = (td.get("code") or f"T{idx + 1}").strip()
        base = code
        k = 2
        while code in used_codes:
            code = f"{base}-{k}"
            k += 1
        used_codes.add(code)
        tcur = conn.execute(
            """INSERT INTO transitions
               (version_id, code, from_platform_id, to_platform_id, ord)
               VALUES (?,?,?,?,?)""",
            (vid, code, fp, tp, idx))
        tid = tcur.lastrowid
        for ord_i, hid in enumerate(hole_ids):
            conn.execute(
                "INSERT INTO transition_holes (transition_id, hole_id, ord) VALUES (?,?,?)",
                (tid, hid, ord_i))
    return vid


def create_route(conn, body: dict) -> dict:
    wall_id = body.get("wall_id")
    wall = _row(conn, "SELECT * FROM walls WHERE id=?", (wall_id,))
    if wall is None:
        raise DomainError(404, "wall_not_found", f"墙面 {wall_id} 不存在")
    name = (body.get("name") or "").strip()
    if not name:
        raise DomainError(400, "missing_fields", "线路需要 name")
    code = (body.get("code") or "").strip() or None
    try:
        cur = conn.execute(
            "INSERT INTO routes (wall_id, code, name) VALUES (?,?,?)",
            (wall_id, code, name))
    except Exception as e:
        raise DomainError(409, "route_exists", f"线路编号 {code} 已存在") from e
    rid = cur.lastrowid
    route = _row(conn, "SELECT * FROM routes WHERE id=?", (rid,))
    vid = _build_version(conn, route, body)
    log_op(conn, "route_created", "route", rid, f"route={name} version={vid}")
    return route_json(conn, rid)


def create_route_version(conn, rid: int, body: dict) -> dict:
    route = _row(conn, "SELECT * FROM routes WHERE id=?", (rid,))
    if route is None:
        raise DomainError(404, "route_not_found", f"线路 {rid} 不存在")
    vid = _build_version(conn, route, body)
    log_op(conn, "route_version_created", "route_version", vid,
           f"route={rid}")
    return route_json(conn, rid)


def route_json(conn, rid: int) -> dict:
    r = _row(conn, "SELECT * FROM routes WHERE id=?", (rid,))
    if r is None:
        raise DomainError(404, "route_not_found", f"线路 {rid} 不存在")
    pmap = platforms_map(conn)
    hmap = holes_map(conn)
    versions = []
    for v in _rows(conn,
                   "SELECT * FROM route_versions WHERE route_id=? ORDER BY version_no",
                   (rid,)):
        g = version_graph(conn, v["id"])
        versions.append({
            "version_id": v["id"],
            "version_no": v["version_no"],
            "note": v["note"],
            "created_at": v["created_at"],
            "entry_platform": platform_view(pmap, g["entry_platform_id"]),
            "exit_platforms": [platform_view(pmap, pid)
                               for pid in g["exit_platform_ids"]],
            "transitions": [
                {
                    "transition_id": t["id"],
                    "code": t["code"],
                    "ord": t["ord"],
                    "from_platform": platform_view(pmap, t["from_platform_id"]),
                    "to_platform": platform_view(pmap, t["to_platform_id"]),
                    "required_holes": [
                        {"hole_id": hid,
                         "hole_code": hmap.get(hid, {}).get("code")}
                        for hid in t["hole_ids"]],
                } for t in g["transitions"]],
        })
    r["versions"] = versions
    r["current_version_id"] = versions[-1]["version_id"] if versions else None
    return r


# ---------------------------------------------------------------------------
# Install / inspect / fault operations
# ---------------------------------------------------------------------------

def install_hold(conn, hid: int, body: dict) -> dict:
    h = _row(conn, "SELECT * FROM holes WHERE id=?", (hid,))
    if h is None:
        raise DomainError(404, "hole_not_found", f"孔位 {hid} 不存在")
    hold_code = (body.get("hold_code") or "").strip()
    if not hold_code:
        raise DomainError(400, "missing_fields", "安装岩点需要 hold_code")
    existing = conn.execute(
        "SELECT id FROM installations WHERE hole_id=? AND removed_at IS NULL",
        (hid,)).fetchone()
    if existing:
        raise DomainError(409, "hole_occupied",
                          f"孔位 {h['code']} 已有当前安装 {existing['id']}；"
                          "需先拆除（计划改装请用批次接口）")
    cur = conn.execute(
        "INSERT INTO installations (wall_id, hole_id, hold_code) VALUES (?,?,?)",
        (h["wall_id"], hid, hold_code))
    iid = cur.lastrowid
    log_op(conn, "installation_installed", "installation", iid,
           f"hole={h['code']} hold={hold_code}")
    return installation_view(conn, iid)


def remove_installation(conn, iid: int, body: dict | None = None) -> dict:
    inst = conn.execute("SELECT * FROM installations WHERE id=?", (iid,)).fetchone()
    if inst is None:
        raise DomainError(404, "installation_not_found", f"安装 {iid} 不存在")
    if inst["removed_at"] is not None:
        raise DomainError(409, "installation_removed", "该安装已经拆除")
    conn.execute("UPDATE installations SET removed_at=datetime('now') WHERE id=?",
                 (iid,))
    log_op(conn, "installation_removed", "installation", iid,
           f"hold={inst['hold_code']}")
    return installation_view(conn, iid)


def add_inspection(conn, iid: int, body: dict) -> dict:
    inst = conn.execute("SELECT * FROM installations WHERE id=?", (iid,)).fetchone()
    if inst is None:
        raise DomainError(404, "installation_not_found", f"安装 {iid} 不存在")
    result = body.get("result")
    if result not in ("pass", "fail"):
        raise DomainError(400, "bad_result", "检验结果必须是 pass 或 fail")
    cur = conn.execute(
        "INSERT INTO inspections (installation_id, result, inspector, note) VALUES (?,?,?,?)",
        (iid, result, body.get("inspector"), body.get("note")))
    irid = cur.lastrowid
    log_op(conn, "inspection", "inspection", irid,
           f"installation={iid} result={result}")
    return {"inspection": _row(conn, "SELECT * FROM inspections WHERE id=?", (irid,)),
            "installation": installation_view(conn, iid)}


def report_fault(conn, body: dict) -> dict:
    iid = body.get("installation_id")
    inst = conn.execute("SELECT * FROM installations WHERE id=?", (iid,)).fetchone()
    if inst is None:
        raise DomainError(404, "installation_not_found",
                          f"安装 {iid} 不存在，无法上报缺陷")
    if inst["removed_at"] is not None:
        raise DomainError(409, "installation_not_current",
                          "只能对当前安装上报缺陷")
    cur = conn.execute(
        "INSERT INTO faults (installation_id, reporter, note) VALUES (?,?,?)",
        (iid, body.get("reporter"), body.get("note")))
    fid = cur.lastrowid
    log_op(conn, "fault_reported", "fault", fid,
           f"installation={iid} reporter={body.get('reporter')}")
    # 缺陷必须受理；立即计算哪些未结单需要现场协助
    assisted = []
    for o in conn.execute("SELECT * FROM orders WHERE status='active' ORDER BY id"):
        oj = order_json(conn, o)
        if oj["assistance_required"]:
            assisted.append(oj)
    return {"fault": _row(conn, "SELECT * FROM faults WHERE id=?", (fid,)),
            "installation": installation_view(conn, iid),
            "assistance_orders": assisted}


def resolve_fault(conn, fid: int, body: dict) -> dict:
    f = conn.execute("SELECT * FROM faults WHERE id=?", (fid,)).fetchone()
    if f is None:
        raise DomainError(404, "fault_not_found", f"故障记录 {fid} 不存在")
    if f["resolved_at"] is not None:
        raise DomainError(409, "fault_already_resolved", "该故障已登记修理完成")
    conn.execute(
        "UPDATE faults SET resolved_at=datetime('now'), resolver=?, resolve_note=? WHERE id=?",
        (body.get("resolver"), body.get("note"), fid))
    log_op(conn, "fault_resolved", "fault", fid,
           f"resolver={body.get('resolver')}")
    frow = _row(conn, "SELECT * FROM faults WHERE id=?", (fid,))
    assisted = []
    for o in conn.execute("SELECT * FROM orders WHERE status='active' ORDER BY id"):
        oj = order_json(conn, o)
        if oj["assistance_required"]:
            assisted.append(oj)
    return {"fault": frow,
            "installation": installation_view(conn, f["installation_id"]),
            "assistance_orders": assisted}


def list_faults(conn, active_only: bool = False) -> list[dict]:
    sql = """
        SELECT f.*, i.hold_code, i.hole_id, h.code AS hole_code
        FROM faults f
        JOIN installations i ON i.id = f.installation_id
        JOIN holes h ON h.id = i.hole_id
    """
    if active_only:
        sql += " WHERE f.resolved_at IS NULL"
    sql += " ORDER BY f.id DESC"
    return _rows(conn, sql)


# ---------------------------------------------------------------------------
# Orders: create / claim / report / cancel
# ---------------------------------------------------------------------------

def create_order(conn, body: dict) -> dict:
    vid = body.get("route_version_id")
    if vid:
        graph = version_graph(conn, int(vid))
    elif body.get("route_id"):
        rv = conn.execute(
            "SELECT id FROM route_versions WHERE route_id=? ORDER BY version_no DESC LIMIT 1",
            (body["route_id"],)).fetchone()
        if rv is None:
            raise DomainError(400, "route_has_no_version", "该线路还没有任何版本")
        graph = version_graph(conn, rv["id"])
    else:
        raise DomainError(400, "missing_route",
                         "需要 route_id（用当前版本）或 route_version_id（固定版本）")

    climber = (body.get("climber_code") or "").strip()
    if not climber:
        raise DomainError(400, "missing_climber", "climber_code 必填")

    entry = graph["entry_platform_id"]
    world = current_world(conn)
    path = find_exit_path(graph["transitions"], world["hole_ok"],
                           entry, graph["exit_platform_ids"], ())
    if path is None:
        raise DomainError(
            409, "no_exit_path",
            "开单时从入口沿当前可用过渡无法到达任一出口（岩点缺失/未检验/有故障），不能发单",
            {"entry_platform_id": entry,
             "exit_platform_ids": graph["exit_platform_ids"],
             "path": path_view(conn, path)})

    cur = conn.execute(
        "INSERT INTO orders (order_no, route_version_id, climber_code, trainer, position_id) "
        "VALUES ('',?,?,?,?)",
        (graph["version"]["id"], climber, body.get("trainer"), entry))
    oid = cur.lastrowid
    conn.execute("UPDATE orders SET order_no=? WHERE id=?",
                 (f"ORD-{oid:04d}", oid))
    log_op(conn, "order_created", "order", oid,
           f"{f'ORD-{oid:04d}'} climber={climber} version={graph['version']['version_no']}")
    return order_json(conn, conn.execute(
        "SELECT * FROM orders WHERE id=?", (oid,)).fetchone())


def claim_step(conn, oid: int, transition_id: int) -> dict:
    o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if o is None:
        raise DomainError(404, "order_not_found", f"训练单 {oid} 不存在")
    if o["status"] != "active":
        raise DomainError(409, "order_closed",
                          f"训练单 {o['order_no']} 状态为 {o['status']}，不能请领")
    # 救援派工存活期间暂停普通请领（派工结束/撤回/自动结束后恢复原规则）。
    from . import rescue
    live_dispatch = rescue.live_dispatch_for_order(conn, oid)
    if live_dispatch is not None:
        raise DomainError(
            409, "rescue_dispatch_active",
            f"训练单 {o['order_no']} 有在途救援派工 {live_dispatch['dispatch_no']}"
            f"（{live_dispatch['status']}），派工期间暂停普通请领",
            {"dispatch_no": live_dispatch["dispatch_no"],
             "status": live_dispatch["status"]})
    if o["pending_instruction_id"]:
        raise DomainError(409, "step_pending",
                          "该单同时只能有一步结果未明，请先回报原指令")

    graph = version_graph(conn, o["route_version_id"])
    t = conn.execute("SELECT * FROM transitions WHERE id=?",
                     (transition_id,)).fetchone()
    if t is None or t["version_id"] != graph["version"]["id"]:
        raise DomainError(404, "transition_not_in_route",
                          "该过渡不属于本单固定使用的线路版本")
    if t["from_platform_id"] != o["position_id"]:
        pmap = platforms_map(conn)
        raise DomainError(
            409, "wrong_position",
            f"该过渡从 {platform_view(pmap, t['from_platform_id'])} 出发，"
            f"而本单最后确认位置是 {platform_view(pmap, o['position_id'])}")

    failed = {r["transition_id"] for r in conn.execute(
        "SELECT transition_id FROM order_failed_transitions WHERE order_id=?",
        (oid,)).fetchall()}
    if t["id"] in failed:
        raise DomainError(409, "transition_failed_for_order",
                          "该选手在本单上已未走成这条过渡，不能再次请领")

    hole_ids = [r["hole_id"] for r in conn.execute(
        "SELECT hole_id FROM transition_holes WHERE transition_id=? ORDER BY ord, hole_id",
        (t["id"],)).fetchall()]
    world = current_world(conn)
    hole_refs: list[tuple[int, int | None]] = []
    missing = []
    hmap = holes_map(conn)
    for hid in hole_ids:
        inst = world["inst_by_hole"].get(hid)
        ok = install_is_usable(inst)
        hole_refs.append((hid, inst["id"] if inst else None))
        if not ok:
            missing.append({
                "hole_id": hid,
                "hole_code": hmap.get(hid, {}).get("code"),
                "installation_id": inst["id"] if inst else None,
                "reason": install_unusable_reason(inst),
            })
    if missing:
        raise DomainError(409, "transition_unavailable",
                          "过渡列出的孔位没有全部具备可用的当前安装",
                          {"missing_holes": missing})

    # 关键闸门：成功与未走成两种结果都必须保得住离场路径。
    success_path = find_exit_path(
        graph["transitions"], world["hole_ok"], t["to_platform_id"],
        graph["exit_platform_ids"], failed)
    failure_path = find_exit_path(
        graph["transitions"], world["hole_ok"], t["from_platform_id"],
        graph["exit_platform_ids"], failed | {t["id"]})
    if success_path is None or failure_path is None:
        pmap = platforms_map(conn)
        raise DomainError(
            409, "claim_unsafe",
            "请领后至少一种结果会失去离场路径，按规则不能请领这一步",
            {
                "success_outcome": {
                    "position": platform_view(pmap, t["to_platform_id"]),
                    "has_exit_path": success_path is not None,
                    "exit_path": path_view(conn, success_path)},
                "failure_outcome": {
                    "position": platform_view(pmap, t["from_platform_id"]),
                    "forbidden_transition_id": t["id"],
                    "has_exit_path": failure_path is not None,
                    "exit_path": path_view(conn, failure_path)},
            })

    cur = conn.execute(
        """INSERT INTO instructions
           (instr_no, order_id, transition_id, from_platform_id, to_platform_id, status)
           VALUES ('',?,?,?,?, 'pending')""",
        (oid, t["id"], t["from_platform_id"], t["to_platform_id"]))
    iid = cur.lastrowid
    conn.execute("UPDATE instructions SET instr_no=? WHERE id=?",
                 (f"INS-{iid:04d}", iid))
    for ord_i, (hid, install_id) in enumerate(hole_refs):
        conn.execute(
            "INSERT INTO instruction_holds (instruction_id, installation_id, hole_id, ord) "
            "VALUES (?,?,?,?)", (iid, install_id, hid, ord_i))
    conn.execute("UPDATE orders SET pending_instruction_id=? WHERE id=?",
                 (iid, oid))
    log_op(conn, "claim", "instruction", iid,
           f"order={o['order_no']} transition={t['code']} "
           f"installations={[h[1] for h in hole_refs]}")
    o2 = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    return {"instruction": instruction_json(conn, iid),
            "order": order_json(conn, o2)}


def report_step(conn, iid: int, body: dict) -> dict:
    result = body.get("result")
    if result not in ("arrived", "stayed"):
        raise DomainError(400, "bad_result",
                          "回报结果必须是 arrived（已到下一台）或 stayed（仍在原台）")
    key = body.get("idempotency_key") or None
    ins = conn.execute("SELECT * FROM instructions WHERE id=?", (iid,)).fetchone()
    if ins is None:
        raise DomainError(404, "instruction_not_found", f"指令 {iid} 不存在")

    existing = conn.execute("SELECT * FROM reports WHERE instruction_id=?",
                            (iid,)).fetchone()
    if existing is not None:
        # 已受理回报的重送：同结果（或同幂等键）取回原结果；冲突拒绝。
        same_key = key is None or existing["idempotency_key"] == key
        if existing["result"] == result and same_key:
            return {
                "duplicated": True,
                "report": dict(existing),
                "instruction": instruction_json(conn, iid),
                "order": order_json(conn, conn.execute(
                    "SELECT * FROM orders WHERE id=?",
                    (ins["order_id"],)).fetchone()),
            }
        raise DomainError(
            409, "conflicting_report",
            "该指令已受理过不同结果的回报，冲突回报被拒绝",
            {"accepted_report": dict(existing)})

    if key is not None:
        dup = conn.execute("SELECT id FROM reports WHERE idempotency_key=?",
                           (key,)).fetchone()
        if dup is not None:
            raise DomainError(409, "idempotency_key_used",
                              "该幂等键已用于另一条回报")

    o = conn.execute("SELECT * FROM orders WHERE id=?",
                     (ins["order_id"],)).fetchone()

    # 救援接管后才到达的旧训练回报：与接管核实相符则留存但不改单，
    # 冲突则拒绝。命中时直接返回救援分支的响应。
    from . import rescue
    rescue_late = rescue.maybe_accept_rescue_late_report(
        conn, iid, ins, o, result, body, key)
    if rescue_late is not None:
        return rescue_late

    if o["pending_instruction_id"] != iid:
        # 迟到的旧回报：绝不推进当前步骤。
        raise DomainError(
            409, "stale_report",
            "这是迟到的旧指令回报，当前步骤已变化，不能据此推进",
            {"instruction_id": iid,
             "current_pending_instruction_id": o["pending_instruction_id"]})

    cur = conn.execute(
        "INSERT INTO reports (instruction_id, result, reporter, note, idempotency_key) "
        "VALUES (?,?,?,?,?)",
        (iid, result, body.get("reporter"), body.get("note"), key))
    rid = cur.lastrowid
    conn.execute(
        "UPDATE instructions SET status='reported', reported_at=datetime('now'), "
        "report_result=? WHERE id=?", (result, iid))

    if result == "arrived":
        graph = version_graph(conn, o["route_version_id"])
        new_pos = ins["to_platform_id"]
        if new_pos in graph["exit_platform_ids"]:
            conn.execute(
                "UPDATE orders SET position_id=?, pending_instruction_id=NULL, "
                "status='completed', completed_at=datetime('now') WHERE id=?",
                (new_pos, o["id"]))
        else:
            conn.execute(
                "UPDATE orders SET position_id=?, pending_instruction_id=NULL WHERE id=?",
                (new_pos, o["id"]))
    else:
        conn.execute(
            "INSERT OR IGNORE INTO order_failed_transitions "
            "(order_id, transition_id, instruction_id) VALUES (?,?,?)",
            (o["id"], ins["transition_id"], iid))
        conn.execute(
            "UPDATE orders SET pending_instruction_id=NULL WHERE id=?", (o["id"],))

    log_op(conn, "report", "report", rid,
           f"instruction={ins['instr_no']} result={result}")
    # 派工尚未接管时，原回报照常更新训练位置；若确认到达出口结单，
    # 同一事务内自动结束派工并释放队与全部备选装备。
    rescue.auto_close_on_exit_report(conn, o["id"], iid)
    o2 = conn.execute("SELECT * FROM orders WHERE id=?", (o["id"],)).fetchone()
    return {"duplicated": False,
            "report": _row(conn, "SELECT * FROM reports WHERE id=?", (rid,)),
            "instruction": instruction_json(conn, iid),
            "order": order_json(conn, o2)}


def cancel_order(conn, oid: int, body: dict) -> dict:
    o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if o is None:
        raise DomainError(404, "order_not_found", f"训练单 {oid} 不存在")
    if o["status"] != "active":
        raise DomainError(409, "order_closed", "训练单已结束")
    from . import rescue
    live_dispatch = rescue.live_dispatch_for_order(conn, oid)
    if live_dispatch is not None:
        raise DomainError(
            409, "rescue_dispatch_active",
            f"训练单 {o['order_no']} 有在途救援派工 {live_dispatch['dispatch_no']}"
            f"（{live_dispatch['status']}），派工期间暂停取消训练",
            {"dispatch_no": live_dispatch["dispatch_no"],
             "status": live_dispatch["status"]})
    if o["pending_instruction_id"]:
        raise DomainError(409, "step_pending",
                          "仍有未明步骤，请先取得现场回报再取消")
    conn.execute(
        "UPDATE orders SET status='cancelled', cancel_reason=? WHERE id=?",
        (body.get("reason") or "教练/管理员登记取消", oid))
    log_op(conn, "order_cancelled", "order", oid, body.get("reason"))
    return order_json(conn, conn.execute(
        "SELECT * FROM orders WHERE id=?", (oid,)).fetchone())


# ---------------------------------------------------------------------------
# Batch modification (planned 拆装) gate + application
# ---------------------------------------------------------------------------

def normalize_batch(conn, items: Any) -> tuple[list[dict], list[dict]]:
    if not isinstance(items, list) or not items:
        raise DomainError(400, "empty_batch", "改装批次 items 必须是非空数组")
    ops: list[dict] = []
    errors: list[dict] = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            errors.append({"index": idx, "code": "item_not_object"})
            continue
        action = it.get("action")
        hole_id = it.get("hole_id")
        hole = None
        if hole_id is not None:
            hole = _row(conn, "SELECT * FROM holes WHERE id=?", (hole_id,))
        if hole is None:
            errors.append({"index": idx, "code": "hole_not_found",
                           "hole_id": hole_id})
            continue
        if action == "remove":
            cur = conn.execute(
                "SELECT * FROM installations WHERE hole_id=? AND removed_at IS NULL",
                (hole_id,)).fetchone()
            want = it.get("installation_id")
            if cur is None:
                errors.append({"index": idx, "code": "no_current_installation",
                               "hole_id": hole_id, "hole_code": hole["code"]})
            elif want is not None and int(want) != cur["id"]:
                errors.append({
                    "index": idx, "code": "installation_mismatch",
                    "hole_id": hole_id, "hole_code": hole["code"],
                    "current_installation_id": cur["id"],
                    "given_installation_id": want})
            else:
                ops.append({"seq": idx, "action": "remove",
                            "hole": dict(hole), "target": dict(cur)})
        elif action == "install":
            hold_code = (it.get("hold_code") or "").strip()
            if not hold_code:
                errors.append({"index": idx, "code": "hold_code_required",
                               "hole_id": hole_id, "hole_code": hole["code"]})
            else:
                ops.append({"seq": idx, "action": "install",
                            "hole": dict(hole), "hold_code": hold_code})
        else:
            errors.append({"index": idx, "code": "bad_action",
                           "action": action, "hole_id": hole_id})
    return ops, errors


def project_world(conn, ops: list[dict]) -> dict:
    """Project the world after applying ops in seq order (in memory)."""
    install_by_hole = {r["hole_id"]: r for r in current_install_rows(conn)}
    removed_ids: set[int] = set()
    for op in ops:
        hid = op["hole"]["id"]
        if op["action"] == "remove":
            cur = install_by_hole.get(hid)
            if cur is None or cur["id"] != op["target"]["id"]:
                raise DomainError(409, "batch_conflict",
                                  "批次内拆除目标与当前安装不一致")
            del install_by_hole[hid]
            removed_ids.add(cur["id"])
        else:
            if hid in install_by_hole:
                raise DomainError(
                    409, "batch_hole_conflict",
                    f"孔位 {op['hole']['code']} 在本批次中仍有当前安装；"
                    "同一孔位换装必须先 remove 再 install")
            # 批次新装：没有检验记录，投影中一律不可用。
            install_by_hole[hid] = {
                "id": None, "hole_id": hid, "hold_code": op["hold_code"],
                "removed_at": None, "latest_inspection": None,
                "active_fault_count": 0, "_new": True}
    hole_ok = {hid: (not inst.get("_new", False)) and install_is_usable(inst)
               for hid, inst in install_by_hole.items()}
    return {"install_by_hole": install_by_hole, "hole_ok": hole_ok,
            "removed_ids": removed_ids}


def evaluate_batch(conn, items: Any) -> dict:
    """Dry-run gate analysis. Never writes anything."""
    ops, errors = normalize_batch(conn, items)
    touched = sorted({int(it["hole_id"]) for it in items
                      if isinstance(it, dict) and it.get("hole_id") is not None})
    report: dict[str, Any] = {
        "allowed": False,
        "errors": errors,
        "touched_hole_ids": touched,
        "affected_orders": [],
        "order_checks": [],
        "pending_instructions": [],
        "candidate_platforms": [],
        "impacted_transitions": [],
        "summary": {"open_orders_checked": 0, "pending_steps_checked": 0},
    }
    if errors:
        return report

    proj = project_world(conn, ops)
    pmap = platforms_map(conn)
    affected: list[dict] = []
    pending_summaries: list[dict] = []
    candidate_ids: set[int] = set()
    open_orders = conn.execute(
        "SELECT * FROM orders WHERE status='active' ORDER BY id").fetchall()
    report["summary"]["open_orders_checked"] = len(open_orders)

    for o in open_orders:
        graph = version_graph(conn, o["route_version_id"])
        failed = {r["transition_id"] for r in conn.execute(
            "SELECT transition_id FROM order_failed_transitions WHERE order_id=?",
            (o["id"],)).fetchall()}
        blockers: list[dict] = []
        positions: list[dict] = []
        pend_id = o["pending_instruction_id"]

        if pend_id:
            report["summary"]["pending_steps_checked"] += 1
            ins = conn.execute("SELECT * FROM instructions WHERE id=?",
                                (pend_id,)).fetchone()
            problems = []
            for h in conn.execute(
                    "SELECT * FROM instruction_holds WHERE instruction_id=? ORDER BY ord",
                    (pend_id,)).fetchall():
                proj_inst = proj["install_by_hole"].get(h["hole_id"])
                survives = (
                    proj_inst is not None
                    and not proj_inst.get("_new", False)
                    and proj_inst["id"] == h["installation_id"]
                    and proj_inst["removed_at"] is None
                    and install_is_usable(proj_inst))
                if not survives:
                    if h["installation_id"] in proj["removed_ids"]:
                        would_be = "listed_installation_removed"
                    elif proj_inst is not None and proj_inst.get("_new"):
                        would_be = "listed_installation_replaced_by_uninspected_new"
                    else:
                        would_be = "listed_installation_becomes_unusable"
                    problems.append({
                        "installation_id": h["installation_id"],
                        "hole_id": h["hole_id"],
                        "would_be": would_be})
            if problems:
                blockers.append({
                    "code": "pending_installation_not_guaranteed",
                    "message": "未决指令列出的具体安装必须在改装后继续可用",
                    "installation_problems": problems})
            pending_summaries.append({
                "instruction_id": ins["id"],
                "instr_no": ins["instr_no"],
                "order_id": o["id"],
                "order_no": o["order_no"],
                "climber_code": o["climber_code"],
                "guaranteed_installations": not problems,
                "installation_problems": problems,
                "from_platform": platform_view(pmap, ins["from_platform_id"]),
                "to_platform": platform_view(pmap, ins["to_platform_id"]),
                "listed_installations": [
                    {"installation_id": h["installation_id"],
                     "hole_id": h["hole_id"]}
                    for h in conn.execute(
                        "SELECT installation_id, hole_id FROM instruction_holds "
                        "WHERE instruction_id=? ORDER BY ord", (pend_id,))],
            })
            specs = [
                (ins["from_platform_id"], "original", {ins["transition_id"]}),
                (ins["to_platform_id"], "destination", set()),
            ]
        else:
            specs = [(o["position_id"], "confirmed", set())]

        for pid, role, extra_forbid in specs:
            path = find_exit_path(
                graph["transitions"], proj["hole_ok"], pid,
                graph["exit_platform_ids"], failed | extra_forbid)
            pv = platform_view(pmap, pid)
            positions.append({"platform": pv, "role": role,
                              "has_exit_path": path is not None,
                              "exit_path": path_view(conn, path)})
            candidate_ids.add(pid)
            if path is None:
                blockers.append({
                    "code": "no_exit_path_after_batch",
                    "message": f"改装后从{ '原台（按未走成处理）' if role == 'original' else ('目的台' if role == 'destination' else '确认位置') } {pv['code']} 无完整离场路径",
                    "platform_id": pid,
                    "position_role": role,
                    "forbidden_transition_ids": sorted(failed | extra_forbid),
                })

        report["order_checks"].append({
            "order_id": o["id"],
            "order_no": o["order_no"],
            "climber_code": o["climber_code"],
            "trainer": o["trainer"],
            "pending_instruction_id": pend_id,
            "positions": [{"platform_code": p["platform"]["code"],
                           "platform_name": p["platform"]["name"],
                           "role": p["role"],
                           "has_exit_path": p["has_exit_path"]}
                          for p in positions],
            "blocker_count": len(blockers),
        })
        if blockers:
            affected.append({
                "order_id": o["id"],
                "order_no": o["order_no"],
                "climber_code": o["climber_code"],
                "trainer": o["trainer"],
                "route": {
                    "route_id": graph["version"]["route_id"],
                    "route_name": graph["version"]["route_name"],
                    "version_id": graph["version"]["id"],
                    "version_no": graph["version"]["version_no"],
                },
                "blockers": blockers,
                "positions": positions,
            })

    if touched:
        qmarks = ",".join("?" * len(touched))
        report["impacted_transitions"] = _rows(
            conn,
            f"""
            SELECT DISTINCT t.id AS transition_id, t.code AS transition_code,
                   t.version_id, rv.version_no, r.id AS route_id,
                   r.name AS route_name, t.from_platform_id, t.to_platform_id
            FROM transition_holes th
            JOIN transitions t ON t.id = th.transition_id
            JOIN route_versions rv ON rv.id = t.version_id
            JOIN routes r ON r.id = rv.route_id
            WHERE th.hole_id IN ({qmarks})
            ORDER BY r.id, rv.version_no, t.id
            """, tuple(touched))
    report["candidate_platforms"] = [
        platform_view(pmap, pid) for pid in sorted(candidate_ids)]
    report["affected_orders"] = affected
    report["pending_instructions"] = pending_summaries
    report["allowed"] = not errors and not affected
    return report


def modification_json(conn, mrow) -> dict:
    m = dict(mrow)
    m["plan"] = json.loads(m["plan_json"]) if m.get("plan_json") else None
    m["evaluation"] = json.loads(m["report_json"]) if m.get("report_json") else None
    m["item_records"] = _rows(
        conn,
        "SELECT * FROM modification_items WHERE modification_id=? ORDER BY seq, id",
        (m["id"],))
    return m


def submit_modification(conn, body: dict) -> dict:
    """Evaluate and atomically apply a batch.

    The rejected path still persists a ``rejected`` modification record
    (with the full impact report) and commits it before raising, so the
    caller can return 409 with a queryable modification id while the field
    state is untouched.
    """
    items = body.get("items")
    requester = body.get("requester")
    note = body.get("note")

    conn.execute("BEGIN IMMEDIATE")
    try:
        report = evaluate_batch(conn, items)
        if not report["allowed"]:
            cur = conn.execute(
                "INSERT INTO modifications (mod_no, requester, note, status, plan_json, report_json) "
                "VALUES ('',?,?, 'rejected',?,?)",
                (requester, note,
                 json.dumps(items, ensure_ascii=False),
                 json.dumps(report, ensure_ascii=False)))
            mid = cur.lastrowid
            conn.execute("UPDATE modifications SET mod_no=? WHERE id=?",
                         (f"MOD-{mid:04d}", mid))
            log_op(conn, "modification_rejected", "modification", mid,
                   f"items={len(items) if isinstance(items,list) else 0} "
                   f"affected_orders={len(report['affected_orders'])}")
            conn.execute("COMMIT")
            m = modification_json(conn, conn.execute(
                "SELECT * FROM modifications WHERE id=?", (mid,)).fetchone())
            raise DomainError(
                409, "modification_rejected",
                "批次未通过保障检查，已整批拒绝；现场状态保持原样",
                {"modification": m, "evaluation": report})

        ops, _errors = normalize_batch(conn, items)
        cur = conn.execute(
            "INSERT INTO modifications (mod_no, requester, note, status, plan_json) "
            "VALUES ('',?,?, 'applied',?)",
            (requester, note, json.dumps(items, ensure_ascii=False)))
        mid = cur.lastrowid
        for op in ops:
            if op["action"] == "remove":
                target = op["target"]
                conn.execute(
                    "UPDATE installations SET removed_at=datetime('now') WHERE id=?",
                    (target["id"],))
                conn.execute(
                    """INSERT INTO modification_items
                       (modification_id, seq, action, hole_id, installation_id, hold_code)
                       VALUES (?,?, 'remove',?,?,?)""",
                    (mid, op["seq"], op["hole"]["id"], target["id"], None))
            else:
                h = op["hole"]
                ic = conn.execute(
                    "INSERT INTO installations (wall_id, hole_id, hold_code, install_batch_id) "
                    "VALUES (?,?,?,?)",
                    (h["wall_id"], h["id"], op["hold_code"], mid))
                new_iid = ic.lastrowid
                conn.execute(
                    """INSERT INTO modification_items
                       (modification_id, seq, action, hole_id, installation_id, hold_code)
                       VALUES (?,?,'install',?,?,?)""",
                    (mid, op["seq"], h["id"], new_iid, op["hold_code"]))
        conn.execute(
            "UPDATE modifications SET mod_no=?, applied_at=datetime('now'), report_json=? WHERE id=?",
            (f"MOD-{mid:04d}",
             json.dumps(report, ensure_ascii=False), mid))
        log_op(conn, "modification_applied", "modification", mid,
               f"items={len(ops)}")
        conn.execute("COMMIT")
        return modification_json(conn, conn.execute(
            "SELECT * FROM modifications WHERE id=?", (mid,)).fetchone())
    except DomainError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
