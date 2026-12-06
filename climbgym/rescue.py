"""救援派工（rescue dispatch）：救援队登记、按件装备与覆盖组合、派工备选、
接管核实、撤回、现场交回，以及与既有训练单/指令回报状态机的衔接。

状态机（全部写操作在单个 ``BEGIN IMMEDIATE`` 事务内“检查 + 写入”）
------------------------------------------------------------------
派工单 ``rescue_dispatches.status``：

    dispatched --接管(takeover)--> active --交回(handover)--> closed
       |                              |
       |--撤回(withdraw)------------> withdrawn   （仅接管前允许）
       |
       `--接管前原回报确认到达出口----> auto_closed

资源占用是派工状态的纯函数（见 :func:`equipment_hold_rows`）：

* 订单 / 队：``status IN ('dispatched','active')`` 即占用；
* 装备：``dispatched`` 时该派工**全部备选**列出的装备都预留
  （同件装备可在同一派工多个备选里重复出现，只算一份占用）；
  接管后只有选中备选（``chosen_option_id``）的装备继续保留，
  其余备选装备在接管事务提交的瞬间即可被别的派工使用；
* 任一终态后全部释放。

与原训练流程的衔接
------------------
* 派工不改变订单与指令；派工后原指令回报照常受理。
* 接管前的在途指令仍受改装闸门保护（``orders.pending_instruction_id`` 不变）。
* 接管时若存在派工时快照的未决指令：
  - 已有原回报 → 救援核实的走步结果必须与回报一致，且看到人的台必须相符；
  - 尚无回报 → 救援核实即该步的现场结论：没走成则登记
    ``order_failed_transitions``（恢复普通训练后该过渡仍不可再试），
    并清除订单未决指针（已核实旧步骤不再算在途）。
* 接管后才到的旧训练回报：与接管记录相符则作为原指令回报**留存**
  （写 ``reports``，指令详情可查），但不改动订单位置/当前动作；
  不符则 ``conflicting_report`` 拒绝、不留存。
* 派工存活期间普通请领与取消暂停（``rescue_dispatch_active``）。
* 交回两种结果：交到方案指定出口 → 订单 completed；
  在接管确认台原地交还 → 订单位置回到该台（若该台是出口同样结单），
  之后按原规则继续。接管后只能交回，不能撤回。

所有派工/接管/撤回/交回都带 ``request_no``，统一进
``rescue_requests`` 台账：同号同参原样重送取回原结果，同号异参拒绝。
"""

from __future__ import annotations

import json
from typing import Any

from .db import log_op
from .domain import (
    DomainError,
    _row,
    _rows,
    assess_order,
    instruction_json,
    order_json,
    platform_view,
    version_graph,
)

LIVE_STATUSES = ("dispatched", "active")
TERMINAL_STATUSES = ("withdrawn", "closed", "auto_closed")

RESULT_TO_OUTCOME = {"arrived": "succeeded", "stayed": "failed"}
OUTCOME_TO_RESULT = {"succeeded": "arrived", "failed": "stayed"}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def canonical_body(body: dict) -> str:
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def require_request_no(body: dict) -> str:
    rn = body.get("request_no")
    if not isinstance(rn, str) or not rn.strip():
        raise DomainError(400, "missing_fields",
                          "需要 request_no（派工/接管/撤回/交回请求号）")
    return rn.strip()


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(400, "bad_body", f"字段 {field} 必须是整数 id")
    return value


def _platform(conn, pid: int) -> dict:
    p = _row(conn, "SELECT * FROM platforms WHERE id=?", (pid,))
    if p is None:
        raise DomainError(404, "platform_not_found", f"落脚台 {pid} 不存在")
    return p


def _team_row(conn, tid: int) -> dict:
    t = _row(conn, "SELECT * FROM rescue_teams WHERE id=?", (tid,))
    if t is None:
        raise DomainError(404, "rescue_team_not_found",
                          f"救援队 {tid} 未登记")
    return t


def resolve_team(conn, body: dict) -> dict:
    """从请求体的 team_id 或 team_no 解析救援队。"""
    if body.get("team_id") is not None:
        return _team_row(conn, _require_int(body["team_id"], "team_id"))
    team_no = body.get("team_no")
    if isinstance(team_no, str) and team_no.strip():
        t = _row(conn, "SELECT * FROM rescue_teams WHERE team_no=?",
                 (team_no.strip(),))
        if t is None:
            raise DomainError(404, "rescue_team_not_found",
                              f"救援队编号 {team_no} 未登记")
        return t
    raise DomainError(400, "missing_fields",
                      "需要 team_id 或 team_no 指定救援队")


def _equipment_row(conn, eid: int) -> dict:
    e = _row(conn, "SELECT * FROM rescue_equipment WHERE id=?", (eid,))
    if e is None:
        raise DomainError(404, "rescue_equipment_not_found",
                          f"便携装备 {eid} 未按件登记")
    return e


def _store_request(conn, key: str, action: str, dispatch_id: int | None,
                   canon: str, payload: dict) -> None:
    conn.execute(
        """INSERT INTO rescue_requests
           (request_no, action, dispatch_id, canonical_json, response_json)
           VALUES (?,?,?,?,?)""",
        (key, action, dispatch_id, canon,
         json.dumps(payload, ensure_ascii=False, default=str)))


def _replay_request(conn, key: str, action: str, dispatch_id: int | None,
                     canon: str) -> dict | None:
    """返回原响应（标记 duplicated）；同号异参/异动作/异单拒绝。

    建派工发生在派工 id 生成之前，``dispatch_id=None`` 时只比对动作与参数。
    """
    ex = _row(conn, "SELECT * FROM rescue_requests WHERE request_no=?", (key,))
    if ex is None:
        return None
    id_mismatch = dispatch_id is not None and ex["dispatch_id"] != dispatch_id
    if ex["action"] != action or id_mismatch \
            or ex["canonical_json"] != canon:
        raise DomainError(
            409, "rescue_request_conflict",
            f"请求号 {key} 已用于另一项救援请求（动作/派工/参数不一致），"
            "同号异参拒绝",
            {"existing": {"action": ex["action"],
                          "dispatch_id": ex["dispatch_id"]},
             "rejected": {"action": action, "dispatch_id": dispatch_id}})
    payload = json.loads(ex["response_json"])
    payload["duplicated"] = True
    return payload


# ---------------------------------------------------------------------------
# 救援队 / 装备登记与视图
# ---------------------------------------------------------------------------

def team_json(conn, trow) -> dict:
    t = dict(trow)
    members = t.get("members_json")
    try:
        t["members"] = json.loads(members) if members else []
    except (json.JSONDecodeError, TypeError):
        t["members"] = [members] if members else []
    cur = _row(
        conn,
        """SELECT d.id, d.dispatch_no, d.status
           FROM rescue_dispatches d
           WHERE d.team_id=? AND d.status IN ('dispatched','active')
           ORDER BY d.id LIMIT 1""", (t["id"],))
    t["current_dispatch"] = dict(cur) if cur else None
    return t


def create_team(conn, body: dict) -> dict:
    team_no = (body.get("team_no") or "").strip() if isinstance(
        body.get("team_no"), str) else ""
    name = (body.get("name") or "").strip() if isinstance(
        body.get("name"), str) else ""
    if not team_no or not name:
        raise DomainError(400, "missing_fields",
                         "登记救援队需要 team_no（队号）和 name（队名）")
    if _row(conn, "SELECT 1 FROM rescue_teams WHERE team_no=?", (team_no,)):
        raise DomainError(409, "rescue_team_exists",
                          f"救援队编号 {team_no} 已登记")
    members = body.get("members") or []
    if isinstance(members, str):
        members_json = json.dumps([members], ensure_ascii=False)
    elif isinstance(members, list):
        if not all(isinstance(x, str) and x.strip() for x in members):
            raise DomainError(400, "bad_team", "members 必须是非空字符串数组")
        members_json = json.dumps([x.strip() for x in members],
                                  ensure_ascii=False)
    else:
        raise DomainError(400, "bad_team", "members 必须是字符串数组")
    cur = conn.execute(
        """INSERT INTO rescue_teams
           (team_no, name, leader, members_json, contact, active)
           VALUES (?,?,?,?,?,1)""",
        (team_no, name, body.get("leader"), members_json, body.get("contact")))
    tid = cur.lastrowid
    log_op(conn, "rescue_team_registered", "rescue_team", tid, team_no)
    return team_json(conn, _row(conn, "SELECT * FROM rescue_teams WHERE id=?",
                               (tid,)))


def list_teams(conn) -> list[dict]:
    return [team_json(conn, r) for r in _rows(
        conn, "SELECT * FROM rescue_teams ORDER BY id")]


def cover_json(conn, crow) -> dict:
    c = dict(crow)
    pmap = {p["id"]: p for p in conn.execute("SELECT * FROM platforms")}
    c["platform"] = platform_view(pmap, c["platform_id"])
    c["exit_platform"] = platform_view(pmap, c["exit_platform_id"])
    return c


def add_cover(conn, equipment_id: int, body: dict) -> dict:
    e = _equipment_row(conn, equipment_id)
    pid = _require_int(body.get("platform_id"), "platform_id")
    xid = _require_int(body.get("exit_platform_id"), "exit_platform_id")
    _platform(conn, pid)
    _platform(conn, xid)
    if pid == xid:
        raise DomainError(400, "bad_cover",
                          "覆盖组合的落脚台与出口不能是同一台；"
                          "起点即出口时走原地确认、不需要装备覆盖")
    try:
        cur = conn.execute(
            """INSERT INTO rescue_equipment_covers
               (equipment_id, platform_id, exit_platform_id, note)
               VALUES (?,?,?,?)""",
            (equipment_id, pid, xid, body.get("note")))
    except Exception as ex:  # unique violation
        raise DomainError(
            409, "rescue_cover_exists",
            f"装备 {e['equip_no']} 已登记覆盖 "
            f"平台#{pid} -> 出口#{xid}") from ex
    cid = cur.lastrowid
    log_op(conn, "rescue_cover_added", "rescue_equipment_cover", cid,
           f"equipment={e['equip_no']} platform={pid} exit={xid}")
    return cover_json(conn, _row(
        conn, "SELECT * FROM rescue_equipment_covers WHERE id=?", (cid,)))


def create_equipment(conn, body: dict) -> dict:
    equip_no = (body.get("equip_no") or "").strip() if isinstance(
        body.get("equip_no"), str) else ""
    name = (body.get("name") or "").strip() if isinstance(
        body.get("name"), str) else ""
    if not equip_no or not name:
        raise DomainError(400, "missing_fields",
                         "登记便携装备需要 equip_no（单件编号）和 name（名称）")
    if _row(conn, "SELECT 1 FROM rescue_equipment WHERE equip_no=?",
            (equip_no,)):
        raise DomainError(409, "rescue_equipment_exists",
                          f"装备编号 {equip_no} 已登记")
    cur = conn.execute(
        """INSERT INTO rescue_equipment (equip_no, name, kind, note)
           VALUES (?,?,?,?)""",
        (equip_no, name, body.get("kind"), body.get("note")))
    eid = cur.lastrowid
    log_op(conn, "rescue_equipment_registered", "rescue_equipment", eid,
           equip_no)
    covers = body.get("covers") or []
    if covers is not None and not isinstance(covers, list):
        raise DomainError(400, "bad_cover", "covers 必须是数组")
    for idx, cv in enumerate(covers):
        if not isinstance(cv, dict):
            raise DomainError(400, "bad_cover", f"covers[{idx}] 必须是对象")
        add_cover(conn, eid, cv)
    return equipment_json(conn, eid)


def _option_state(d: dict, o: dict) -> dict:
    """Compute the per-alternative equipment lifecycle state."""
    chosen = d["chosen_option_id"] == o["id"]
    if d["status"] == "dispatched":
        return {"state": "reserved",
                "since": d["created_at"], "released_at": None,
                "returned_at": None}
    if d["status"] == "active":
        if chosen:
            return {"state": "in_use",
                    "since": d["taken_over_at"] or d["created_at"],
                    "released_at": None, "returned_at": None}
        return {"state": "released_alternative",
                "since": d["created_at"],
                "released_at": d["taken_over_at"], "returned_at": None}
    if d["status"] == "closed":
        if chosen:
            return {"state": "returned",
                    "since": d["taken_over_at"] or d["created_at"],
                    "released_at": None,
                    "returned_at": d["handover_at"] or d["closed_at"]}
        return {"state": "released_alternative",
                "since": d["created_at"],
                "released_at": d["taken_over_at"], "returned_at": None}
    if d["status"] == "withdrawn":
        return {"state": "released_with_dispatch",
                "since": d["created_at"],
                "released_at": d["withdrawn_at"] or d["closed_at"],
                "returned_at": None}
    # auto_closed
    return {"state": "released_order_reached_exit",
            "since": d["created_at"],
            "released_at": d["closed_at"], "returned_at": None}


def equipment_history(conn, eid: int) -> list[dict]:
    pmap = platforms_map_safe(conn)
    rows = _rows(
        conn,
        """
        SELECT o.id AS option_id, o.ord, o.platform_id, o.exit_platform_id,
               o.dispatch_id, d.dispatch_no, d.status AS dispatch_status,
               d.created_at, d.taken_over_at, d.handover_at, d.withdrawn_at,
               d.closed_at, d.chosen_option_id, d.end_reason
        FROM rescue_dispatch_options o
        JOIN rescue_dispatches d ON d.id = o.dispatch_id
        WHERE o.equipment_id=?
        ORDER BY d.id, o.ord, o.id
        """, (eid,))
    out = []
    for r in rows:
        state = _option_state(
            {"status": r["dispatch_status"],
             "chosen_option_id": r["chosen_option_id"],
             "created_at": r["created_at"], "taken_over_at": r["taken_over_at"],
             "handover_at": r["handover_at"], "withdrawn_at": r["withdrawn_at"],
             "closed_at": r["closed_at"]},
            {"id": r["option_id"]})
        out.append({
            "dispatch_id": r["dispatch_id"], "dispatch_no": r["dispatch_no"],
            "dispatch_status": r["dispatch_status"],
            "option_id": r["option_id"],
            "platform": platform_view(pmap, r["platform_id"]),
            "exit_platform": platform_view(pmap, r["exit_platform_id"]),
            "state": state["state"],
            "reserved_at": r["created_at"],
            "released_at": state["released_at"],
            "returned_at": state["returned_at"],
            "end_reason": r["end_reason"],
        })
    return out


def platforms_map_safe(conn) -> dict[int, dict]:
    return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM platforms")}


def equipment_current_hold(conn, eid: int) -> dict | None:
    """Current occupancy of one piece (derived from live dispatch state)."""
    rows = equipment_hold_rows(conn, equipment_id=eid)
    return rows[0] if rows else None


def equipment_json(conn, eid: int) -> dict:
    e = _equipment_row(conn, eid)
    e["covers"] = [cover_json(conn, r) for r in _rows(
        conn,
        "SELECT * FROM rescue_equipment_covers WHERE equipment_id=? ORDER BY id",
        (eid,))]
    hold = equipment_current_hold(conn, eid)
    e["current_hold"] = _hold_view(hold) if hold else None
    e["assignment_history"] = equipment_history(conn, eid)
    return e


def list_equipment(conn) -> list[dict]:
    out = []
    for e in _rows(conn, "SELECT * FROM rescue_equipment ORDER BY id"):
        ej = dict(e)
        ej["covers"] = [cover_json(conn, r) for r in _rows(
            conn,
            "SELECT * FROM rescue_equipment_covers WHERE equipment_id=? ORDER BY id",
            (e["id"],))]
        hold = equipment_current_hold(conn, e["id"])
        ej["current_hold"] = _hold_view(hold) if hold else None
        out.append(ej)
    return out


# ---------------------------------------------------------------------------
# 占用推导 / 资源总览
# ---------------------------------------------------------------------------

def equipment_hold_rows(conn, equipment_id: int | None = None) -> list[dict]:
    """All current equipment holdings implied by live dispatch states.

    A dispatched dispatch reserves every listed option equipment; an active
    dispatch keeps only its chosen option.  Rows may repeat the same equipment
    for several options of one dispatched dispatch (same dispatch).
    """
    sql = """
        SELECT o.equipment_id AS equipment_id, o.id AS option_id,
               o.dispatch_id, d.dispatch_no, d.status AS dispatch_status,
               d.chosen_option_id, o.platform_id, o.exit_platform_id,
               e.equip_no, e.name AS equipment_name
        FROM rescue_dispatch_options o
        JOIN rescue_dispatches d ON d.id = o.dispatch_id
        JOIN rescue_equipment e ON e.id = o.equipment_id
        WHERE o.equipment_id IS NOT NULL
          AND (d.status='dispatched'
               OR (d.status='active' AND o.id = d.chosen_option_id))
    """
    args: list = []
    if equipment_id is not None:
        sql += " AND o.equipment_id=?"
        args.append(equipment_id)
    sql += " ORDER BY d.id, o.ord, o.id"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _hold_view(r: dict) -> dict:
    return {
        "equipment_id": r["equipment_id"],
        "equip_no": r["equip_no"],
        "equipment_name": r["equipment_name"],
        "dispatch_id": r["dispatch_id"],
        "dispatch_no": r["dispatch_no"],
        "dispatch_status": r["dispatch_status"],
        "option_id": r["option_id"],
        "platform_id": r["platform_id"],
        "exit_platform_id": r["exit_platform_id"],
        "role": "kept_for_scene" if (
            r["dispatch_status"] == "active"
            and r["option_id"] == r["chosen_option_id"]) else "reserved_alternative",
    }


def live_dispatch_for_order(conn, oid: int) -> dict | None:
    return _row(
        conn,
        """SELECT * FROM rescue_dispatches
           WHERE order_id=? AND status IN ('dispatched','active')
           ORDER BY id LIMIT 1""", (oid,))


def resource_overview(conn) -> dict:
    occupied_teams = [team_json(conn, r) for r in _rows(
        conn,
        """SELECT t.* FROM rescue_teams t
           JOIN rescue_dispatches d ON d.team_id=t.id
           WHERE d.status IN ('dispatched','active')
           GROUP BY t.id ORDER BY t.id""")]
    occupied_orders = []
    for r in _rows(
            conn,
            """SELECT d.id AS dispatch_id, d.dispatch_no, d.status,
                      d.team_id, o.id AS order_id, o.order_no,
                      o.climber_code, o.trainer, o.status AS order_status
               FROM rescue_dispatches d
               JOIN orders o ON o.id=d.order_id
               WHERE d.status IN ('dispatched','active')
               ORDER BY d.id"""):
        occupied_orders.append(dict(r))

    hold_rows = equipment_hold_rows(conn)
    grouped: dict[int, dict] = {}
    pmap = platforms_map_safe(conn)
    for r in hold_rows:
        g = grouped.setdefault(r["equipment_id"], {
            "equipment_id": r["equipment_id"],
            "equip_no": r["equip_no"], "equipment_name": r["equipment_name"],
            "holds": []})
        g["holds"].append({
            "dispatch_id": r["dispatch_id"],
            "dispatch_no": r["dispatch_no"],
            "dispatch_status": r["dispatch_status"],
            "option_id": r["option_id"],
            "role": "kept_for_scene" if (
                r["dispatch_status"] == "active"
                and r["option_id"] == r["chosen_option_id"])
                else "reserved_alternative",
            "platform": platform_view(pmap, r["platform_id"]),
            "exit_platform": platform_view(pmap, r["exit_platform_id"]),
        })
    occupied_equipment = list(grouped.values())
    return {
        "summary": {
            "teams_registered": conn.execute(
                "SELECT COUNT(*) FROM rescue_teams").fetchone()[0],
            "teams_occupied": len(occupied_teams),
            "equipment_registered": conn.execute(
                "SELECT COUNT(*) FROM rescue_equipment").fetchone()[0],
            "equipment_pieces_occupied": len(occupied_equipment),
            "orders_with_live_dispatch": len(occupied_orders),
            "dispatches_dispatched": conn.execute(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='dispatched'"
            ).fetchone()[0],
            "dispatches_active": conn.execute(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='active'"
            ).fetchone()[0],
        },
        "occupied_teams": occupied_teams,
        "occupied_orders": occupied_orders,
        "occupied_equipment": occupied_equipment,
    }


# ---------------------------------------------------------------------------
# 派工序列化
# ---------------------------------------------------------------------------

def dispatch_json(conn, did: int) -> dict:
    d = _row(conn, "SELECT * FROM rescue_dispatches WHERE id=?", (did,))
    if d is None:
        raise DomainError(404, "rescue_dispatch_not_found",
                          f"救援派工 {did} 不存在")
    d = dict(d)
    pmap = platforms_map_safe(conn)
    order = _row(conn, "SELECT * FROM orders WHERE id=?", (d["order_id"],))
    graph = version_graph(conn, order["route_version_id"]) if order else None
    team = _row(conn, "SELECT * FROM rescue_teams WHERE id=?", (d["team_id"],))

    options = []
    for o in _rows(conn,
                   "SELECT * FROM rescue_dispatch_options WHERE dispatch_id=? "
                   "ORDER BY ord, id", (did,)):
        o = dict(o)
        est = _row(conn, "SELECT * FROM rescue_equipment WHERE id=?",
                   (o["equipment_id"],)) if o["equipment_id"] else None
        state = _option_state(d, o)
        options.append({
            "option_id": o["id"],
            "ord": o["ord"],
            "platform": platform_view(pmap, o["platform_id"]),
            "exit_platform": platform_view(pmap, o["exit_platform_id"]),
            "equipment": ({"equipment_id": est["id"], "equip_no": est["equip_no"],
                          "name": est["name"], "kind": est["kind"]}
                         if est else None),
            "in_place_confirmation": o["equipment_id"] is None,
            "lifecycle": state,
            "chosen": d["chosen_option_id"] == o["id"],
        })

    source_instr = None
    if d["source_instruction_id"]:
        ins = _row(conn,
                   "SELECT instr_no, status, report_result FROM instructions "
                   "WHERE id=?", (d["source_instruction_id"],))
        source_instr = dict(ins) if ins else None

    timeline = [{
        "event": "created", "at": d["created_at"],
        "by": d["requested_by"],
        "detail": f"派工号 {d['dispatch_no']}，队 {team['team_no'] if team else d['team_id']}，"
                  f"{len(options)} 个备选",
    }]
    if d["taken_over_at"]:
        timeline.append({
            "event": "takeover", "at": d["taken_over_at"],
            "by": d["takeover_responder"],
            "team_id": d["takeover_team_id"] or d["team_id"],
            "seen_platform": platform_view(pmap, d["takeover_seen_platform_id"]),
            "verified_result": d["verified_result"],
            "request_no": d["takeover_request_no"],
        })
    if d["withdrawn_at"]:
        timeline.append({
            "event": "withdrawn", "at": d["withdrawn_at"],
            "by": d["withdrawn_by"], "reason": d["withdraw_reason"],
            "request_no": d["withdraw_request_no"],
        })
    if d["handover_at"]:
        timeline.append({
            "event": "handover", "at": d["handover_at"],
            "by": d["handover_responder"],
            "outcome": d["handover_outcome"],
            "platform": platform_view(pmap, d["handover_platform_id"]),
            "note": d["handover_note"],
            "request_no": d["handover_request_no"],
        })
    if d["status"] == "auto_closed" and d["closed_at"]:
        timeline.append({
            "event": "auto_closed", "at": d["closed_at"],
            "reason": d["end_reason"],
            "detail": "接管前原训练回报确认人已到出口，派工自动结束并释放资源",
        })

    audit_ops = _rows(
        conn,
        "SELECT seq, op, detail, created_at FROM op_log "
        "WHERE ref_type='rescue_dispatch' AND ref_id=? ORDER BY seq", (did,))

    return {
        "dispatch_id": d["id"],
        "dispatch_no": d["dispatch_no"],
        "request_no": d["request_no"],
        "status": d["status"],
        "end_reason": d["end_reason"],
        "requested_by": d["requested_by"],
        "note": d["note"],
        "created_at": d["created_at"],
        "closed_at": d["closed_at"],
        "order": {
            "order_id": order["id"] if order else d["order_id"],
            "order_no": order["order_no"] if order else None,
            "climber_code": order["climber_code"] if order else None,
            "trainer": order["trainer"] if order else None,
            "status": order["status"] if order else None,
            "position": platform_view(pmap, order["position_id"]) if order else None,
            "route": ({
                "route_id": graph["version"]["route_id"],
                "route_name": graph["version"]["route_name"],
                "version_id": graph["version"]["id"],
                "version_no": graph["version"]["version_no"],
            } if graph else None),
        },
        "team": team_json(conn, team) if team else {"team_id": d["team_id"]},
        "source_instruction": source_instr,
        "options": options,
        "takeover": (None if not d["taken_over_at"] else {
            "at": d["taken_over_at"],
            "responder": d["takeover_responder"],
            "team_id": d["takeover_team_id"] or d["team_id"],
            "seen_platform": platform_view(pmap, d["takeover_seen_platform_id"]),
            "verified_result": d["verified_result"],
            "verified_instruction_id": d["verified_instruction_id"],
            "request_no": d["takeover_request_no"],
        }),
        "withdraw": (None if not d["withdrawn_at"] else {
            "at": d["withdrawn_at"], "by": d["withdrawn_by"],
            "reason": d["withdraw_reason"], "request_no": d["withdraw_request_no"],
        }),
        "handover": (None if not d["handover_at"] else {
            "at": d["handover_at"], "responder": d["handover_responder"],
            "outcome": d["handover_outcome"],
            "platform": platform_view(pmap, d["handover_platform_id"]),
            "note": d["handover_note"], "request_no": d["handover_request_no"],
        }),
        "timeline": timeline,
        "audit_ops": audit_ops,
    }


def list_dispatches(conn, status: str | None = None,
                    order_id: int | None = None,
                    team_id: int | None = None) -> list[dict]:
    where, args = [], []
    if status:
        if status not in ("dispatched", "active", "withdrawn", "closed",
                          "auto_closed", "all"):
            raise DomainError(400, "bad_status",
                              "status 必须是 dispatched/active/withdrawn/closed/"
                              "auto_closed/all")
        if status != "all":
            where.append("d.status=?")
            args.append(status)
    if order_id is not None:
        where.append("d.order_id=?")
        args.append(order_id)
    if team_id is not None:
        where.append("d.team_id=?")
        args.append(team_id)
    sql = "SELECT d.id FROM rescue_dispatches d"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY d.id DESC"
    return [dispatch_json(conn, r["id"]) for r in _rows(conn, sql, tuple(args))]


# ---------------------------------------------------------------------------
# 建派工
# ---------------------------------------------------------------------------

def create_dispatch(conn, body: dict) -> tuple[dict, bool]:
    key = require_request_no(body)
    canon = canonical_body(body)
    replay = _replay_request(conn, key, "dispatch", None, canon)
    if replay is not None:
        return replay, True

    oid = _require_int(body.get("order_id"), "order_id")
    o = _row(conn, "SELECT * FROM orders WHERE id=?", (oid,))
    if o is None:
        raise DomainError(404, "order_not_found", f"训练单 {oid} 不存在")
    if o["status"] != "active":
        raise DomainError(409, "order_closed",
                          f"训练单 {o['order_no']} 状态为 {o['status']}，"
                          "不能派救援工")

    assess = assess_order(conn, o)
    if not assess["assistance"]:
        raise DomainError(
            409, "order_not_assistance_required",
            f"训练单 {o['order_no']} 当前不需要现场协助；"
            "只能为 /api/assistance 中的未结单派工",
            {"order_no": o["order_no"],
             "assistance_reasons": assess["reasons"],
             "possible_positions": assess["positions"]})
    possible_ids = {p["platform_id"] for p in assess["positions"]}

    team = resolve_team(conn, body)

    raw_options = body.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        raise DomainError(400, "missing_fields",
                          "options 必须是非空数组：为每个可能落脚台各提供一个备选")

    graph = version_graph(conn, o["route_version_id"])
    exit_ids = set(graph["exit_platform_ids"])
    pmap = platforms_map_safe(conn)

    norm: list[dict] = []
    provided_ids: set[int] = set()
    for idx, op in enumerate(raw_options):
        if not isinstance(op, dict):
            raise DomainError(400, "bad_dispatch_options",
                              f"options[{idx}] 必须是对象")
        pid = _require_int(op.get("platform_id"), f"options[{idx}].platform_id")
        xid = _require_int(op.get("exit_platform_id"),
                           f"options[{idx}].exit_platform_id")
        if pid in provided_ids:
            raise DomainError(400, "duplicate_option_platform",
                              f"备选 {idx} 的落脚台 {pid} 重复："
                              "每个可能落脚台只能有一个备选")
        provided_ids.add(pid)
        _platform(conn, pid)
        _platform(conn, xid)
        eid = op.get("equipment_id")
        if eid is not None:
            eid = _require_int(eid, f"options[{idx}].equipment_id")
            _equipment_row(conn, eid)
        norm.append({"ord": idx, "platform_id": pid, "exit_platform_id": xid,
                     "equipment_id": eid})

    # 规则：备选平台集合必须与派工当时的全部可能落脚台一一对应。
    if provided_ids != possible_ids:
        raise DomainError(
            409, "dispatch_options_mismatch",
            "备选必须覆盖派工当时该单的每一个可能落脚台，且不能多出",
            {"possible_platform_ids": sorted(possible_ids),
             "provided_platform_ids": sorted(provided_ids),
             "possible_positions": [
                 {"platform_id": p["platform_id"], "code": p["code"],
                  "role": p["role"]} for p in assess["positions"]]})

    # 规则：每个备选都必须能兑现（出口属于本单版本；装备覆盖组合已登记；
    # 起点即出口时原地确认、不带装备）。
    problems: list[dict] = []
    equipment_ids: list[int] = []
    for op in norm:
        pid, xid, eid = op["platform_id"], op["exit_platform_id"], op["equipment_id"]
        pv = platform_view(pmap, pid)
        xv = platform_view(pmap, xid)
        if xid not in exit_ids:
            problems.append({
                "code": "exit_not_in_order_version",
                "platform": pv, "exit_platform": xv,
                "message": f"出口 {xv['code']} 不是该训练单固定版本的出口"})
        if pid == xid:
            if eid is not None:
                problems.append({
                    "code": "inplace_option_with_equipment",
                    "platform": pv,
                    "message": f"落脚台 {pv['code']} 本身已是该单出口，"
                               "应安排原地确认，不能再指定装备"})
            op["equipment_id"] = None
            continue
        if eid is None:
            problems.append({
                "code": "equipment_required",
                "platform": pv, "exit_platform": xv,
                "message": f"从 {pv['code']} 到出口 {xv['code']} 的备选必须指定装备"})
            continue
        cover = _row(
            conn,
            """SELECT c.id FROM rescue_equipment_covers c
               WHERE c.equipment_id=? AND c.platform_id=? AND c.exit_platform_id=?""",
            (eid, pid, xid))
        if cover is None:
            eq = _equipment_row(conn, eid)
            problems.append({
                "code": "equipment_cover_not_registered",
                "equipment_id": eid, "equip_no": eq["equip_no"],
                "platform": pv, "exit_platform": xv,
                "message": f"装备 {eq['equip_no']} 未登记覆盖 "
                           f"{pv['code']} -> {xv['code']} 这一段"})
        else:
            equipment_ids.append(eid)

    if problems:
        raise DomainError(
            409, "dispatch_plan_unfulfillable",
            "并非所有备选都能兑现，未发放派工号；请补齐装备覆盖或修正出口",
            {"problems": problems})

    # 资源独占：一张单 / 一支队 / 一件装备同时只能参加一张“仍在使用”的派工。
    existing_order = live_dispatch_for_order(conn, oid)
    if existing_order is not None:
        raise DomainError(
            409, "order_already_dispatched",
            f"训练单 {o['order_no']} 已在派工 {existing_order['dispatch_no']}"
            f"（{existing_order['status']}）中，不能重复派工",
            {"dispatch_no": existing_order["dispatch_no"],
             "status": existing_order["status"]})

    team_busy = _row(
        conn,
        """SELECT id, dispatch_no, status FROM rescue_dispatches
           WHERE team_id=? AND status IN ('dispatched','active')
           ORDER BY id LIMIT 1""", (team["id"],))
    if team_busy is not None:
        raise DomainError(
            409, "team_already_busy",
            f"救援队 {team['team_no']} 正在执行派工 {team_busy['dispatch_no']}"
            f"（{team_busy['status']}），同一支队不能同时参加两张派工",
            {"dispatch_no": team_busy["dispatch_no"],
             "status": team_busy["status"]})

    hold_map = {r["equipment_id"]: r for r in equipment_hold_rows(conn)}
    for eid in dict.fromkeys(equipment_ids):  # 同派工内重复只查一次
        hold = hold_map.get(eid)
        if hold is not None:
            eq = _equipment_row(conn, eid)
            raise DomainError(
                409, "equipment_already_busy",
                f"装备 {eq['equip_no']} 已被派工 {hold['dispatch_no']}"
                f"（{hold['dispatch_status']}）占用，不能列入新派工",
                {"equipment_id": eid, "equip_no": eq["equip_no"],
                 "dispatch_no": hold["dispatch_no"],
                 "dispatch_status": hold["dispatch_status"]})

    # 全部检查通过：发派工号并落库（同一事务）。
    cur = conn.execute(
        """INSERT INTO rescue_dispatches
           (dispatch_no, request_no, order_id, team_id, status,
            source_instruction_id, requested_by, note, request_json)
           VALUES ('',?, ?, ?, 'dispatched', ?, ?, ?, ?)""",
        (key, oid, team["id"], o["pending_instruction_id"],
         body.get("requested_by") or body.get("operator"),
         body.get("note"), canon))
    did = cur.lastrowid
    conn.execute("UPDATE rescue_dispatches SET dispatch_no=? WHERE id=?",
                (f"DSP-{did:04d}", did))
    for op in norm:
        conn.execute(
            """INSERT INTO rescue_dispatch_options
               (dispatch_id, ord, platform_id, exit_platform_id, equipment_id)
               VALUES (?,?,?,?,?)""",
            (did, op["ord"], op["platform_id"], op["exit_platform_id"],
             op["equipment_id"]))
    dno = f"DSP-{did:04d}"
    log_op(conn, "rescue_dispatch_created", "rescue_dispatch", did,
           f"{dno} order={o['order_no']} team={team['team_no']} "
           f"options={len(norm)} equipment={sorted(set(equipment_ids))}")
    dj = dispatch_json(conn, did)
    payload = {"duplicated": False, "dispatch": dj}
    _store_request(conn, key, "dispatch", did, canon, payload)
    return payload, False


# ---------------------------------------------------------------------------
# 接管
# ---------------------------------------------------------------------------

def takeover(conn, did: int, body: dict) -> tuple[dict, bool]:
    key = require_request_no(body)
    canon = canonical_body(body)
    replay = _replay_request(conn, key, "takeover", did, canon)
    if replay is not None:
        return replay, True

    d = _row(conn, "SELECT * FROM rescue_dispatches WHERE id=?", (did,))
    if d is None:
        raise DomainError(404, "rescue_dispatch_not_found",
                          f"救援派工 {did} 不存在")
    if d["status"] != "dispatched":
        raise DomainError(
            409, "dispatch_already_taken_over" if d["status"] == "active"
            else "dispatch_closed",
            f"派工 {d['dispatch_no']} 当前状态为 {d['status']}，"
            "只有 dispatched（尚未接管）的派工可以接管",
            {"dispatch_no": d["dispatch_no"], "status": d["status"]})

    team = resolve_team(conn, body)
    if team["id"] != d["team_id"]:
        assigned = _team_row(conn, d["team_id"])
        raise DomainError(
            403, "rescue_team_mismatch",
            f"只有被派出的救援队 {assigned['team_no']} 可以确认接管；"
            f"请求方是 {team['team_no']}",
            {"assigned_team_no": assigned["team_no"],
             "request_team_no": team["team_no"]})

    responder = (body.get("responder") or "").strip() \
        if isinstance(body.get("responder"), str) else ""
    if not responder:
        raise DomainError(400, "missing_fields",
                          "接管需要 responder（确认接管的队员姓名）")

    seen = _require_int(body.get("seen_platform_id"), "seen_platform_id")
    seen_p = _platform(conn, seen)

    o = _row(conn, "SELECT * FROM orders WHERE id=?", (d["order_id"],))
    if o is None:
        raise DomainError(404, "order_not_found", "派工关联的训练单不存在")
    if o["status"] != "active":
        raise DomainError(409, "order_closed",
                          f"训练单 {o['order_no']} 已结束（{o['status']}），"
                          "不能接管")

    assess = assess_order(conn, o)
    possible_ids = {p["platform_id"] for p in assess["positions"]}
    if seen not in possible_ids:
        raise DomainError(
            409, "takeover_position_not_possible",
            f"救援队只能在仍可能的落脚台接管；{seen_p['code']} "
            "不在该单当前可能位置中",
            {"seen_platform_id": seen,
             "possible_platform_ids": sorted(possible_ids),
             "possible_positions": [
                 {"platform_id": p["platform_id"], "code": p["code"],
                  "role": p["role"]} for p in assess["positions"]]})

    opt = _row(
        conn,
        "SELECT * FROM rescue_dispatch_options WHERE dispatch_id=? AND platform_id=?",
        (did, seen))
    if opt is None:
        raise DomainError(
            409, "takeover_option_missing",
            f"接管台 {seen_p['code']} 不在派工备选内，无法选定现场方案")

    step_outcome = body.get("step_outcome")
    source_iid = d["source_instruction_id"]
    verified: str | None = None

    if source_iid is not None:
        if step_outcome not in ("succeeded", "failed"):
            raise DomainError(
                400, "bad_step_outcome",
                "派工时该单有未决训练指令；接管必须核实那一步"
                "走成(succeeded)或没走成(failed)，以此确认救援起点")
        ins = _row(conn, "SELECT * FROM instructions WHERE id=?",
                   (source_iid,))
        rep = _row(conn, "SELECT * FROM reports WHERE instruction_id=?",
                   (source_iid,))
        if rep is not None:
            # 接管前原回报已到：救援核实必须与之一致。
            mapped = RESULT_TO_OUTCOME[rep["result"]]
            if step_outcome != mapped:
                raise DomainError(
                    409, "takeover_verification_conflict",
                    "接管核实的走步结果与已受理的原训练回报不符，"
                    "不能确认救援起点",
                    {"reported_result": rep["result"],
                     "mapped_outcome": mapped,
                     "takeover_verified": step_outcome,
                     "instr_no": ins["instr_no"]})
            expected_pid = ins["to_platform_id"] if mapped == "succeeded" \
                else ins["from_platform_id"]
            if seen != expected_pid:
                raise DomainError(
                    409, "takeover_seen_mismatch",
                    "看到人的落脚台与原回报确定的位置不一致",
                    {"seen_platform_id": seen,
                     "expected_platform_id": expected_pid})
        else:
            # 原回报尚未到：救援核实即该步的现场结论，并固化训练后果。
            expected_pid = ins["to_platform_id"] \
                if step_outcome == "succeeded" else ins["from_platform_id"]
            if seen != expected_pid:
                raise DomainError(
                    409, "takeover_verification_mismatch",
                    "核实的走步结果与看到人的落脚台互相矛盾，"
                    "无法确认救援起点（succeeded 应在目的台，"
                    "failed 应在原台）",
                    {"seen_platform_id": seen,
                     "expected_platform_id": expected_pid,
                     "step_outcome": step_outcome})
            if step_outcome == "failed":
                conn.execute(
                    """INSERT OR IGNORE INTO order_failed_transitions
                       (order_id, transition_id, instruction_id)
                       VALUES (?,?,?)""",
                    (o["id"], ins["transition_id"], source_iid))
            if o["pending_instruction_id"] == source_iid:
                conn.execute(
                    "UPDATE orders SET pending_instruction_id=NULL WHERE id=?",
                    (o["id"],))
        verified = step_outcome
    elif step_outcome is not None:
        raise DomainError(
            400, "bad_step_outcome",
            "派工时该单没有未决训练指令，接管不需要 step_outcome")
    elif seen != o["position_id"]:
        raise DomainError(
            409, "takeover_position_mismatch",
            "无未决指令时，接管台必须等于订单最后确认位置",
            {"seen_platform_id": seen, "order_position_id": o["position_id"]})

    now = conn.execute("SELECT datetime('now')").fetchone()[0]
    conn.execute(
        """UPDATE rescue_dispatches SET
             status='active', chosen_option_id=?, taken_over_at=?,
             takeover_request_no=?, takeover_responder=?, takeover_team_id=?,
             takeover_seen_platform_id=?, verified_result=?,
             verified_instruction_id=?
           WHERE id=?""",
        (opt["id"], now, key, responder, team["id"], seen, verified,
         source_iid, did))
    log_op(conn, "rescue_takeover", "rescue_dispatch", did,
           f"{d['dispatch_no']} team={team['team_no']} "
           f"responder={responder} seen={seen_p['code']} "
           f"verified={verified or 'no_pending_step'} "
           f"chosen_option={opt['id']}")
    dj = dispatch_json(conn, did)
    payload = {"duplicated": False, "dispatch": dj}
    _store_request(conn, key, "takeover", did, canon, payload)
    return payload, False


# ---------------------------------------------------------------------------
# 撤回（仅接管前）
# ---------------------------------------------------------------------------

def withdraw(conn, did: int, body: dict) -> tuple[dict, bool]:
    key = require_request_no(body)
    canon = canonical_body(body)
    replay = _replay_request(conn, key, "withdraw", did, canon)
    if replay is not None:
        return replay, True

    d = _row(conn, "SELECT * FROM rescue_dispatches WHERE id=?", (did,))
    if d is None:
        raise DomainError(404, "rescue_dispatch_not_found",
                          f"救援派工 {did} 不存在")
    if d["status"] == "active":
        raise DomainError(
            409, "takeover_cannot_withdraw",
            "派工已被救援队接管，不能用撤回代替现场交回；请调用交回接口",
            {"dispatch_no": d["dispatch_no"], "status": d["status"]})
    if d["status"] != "dispatched":
        raise DomainError(
            409, "dispatch_closed",
            f"派工 {d['dispatch_no']} 已终态（{d['status']}），不能撤回",
            {"dispatch_no": d["dispatch_no"], "status": d["status"]})

    operator = body.get("operator") or body.get("withdrawn_by")
    operator = operator.strip() if isinstance(operator, str) and operator.strip() \
        else "值班员"
    reason = body.get("reason")
    reason = reason.strip() if isinstance(reason, str) and reason.strip() \
        else "值班员接管前主动撤回，训练单按原规则继续办理"
    now = conn.execute("SELECT datetime('now')").fetchone()[0]
    conn.execute(
        """UPDATE rescue_dispatches SET
             status='withdrawn', withdrawn_at=?, withdraw_request_no=?,
             withdrawn_by=?, withdraw_reason=?, closed_at=?,
             end_reason='officer_withdrawn'
           WHERE id=?""",
        (now, key, operator, reason, now, did))
    log_op(conn, "rescue_withdrawn", "rescue_dispatch", did,
           f"{d['dispatch_no']} by={operator} reason={reason}")
    dj = dispatch_json(conn, did)
    payload = {"duplicated": False, "dispatch": dj}
    _store_request(conn, key, "withdraw", did, canon, payload)
    return payload, False


# ---------------------------------------------------------------------------
# 交回（接管后唯一终结方式）
# ---------------------------------------------------------------------------

def handover(conn, did: int, body: dict) -> tuple[dict, bool]:
    key = require_request_no(body)
    canon = canonical_body(body)
    replay = _replay_request(conn, key, "handover", did, canon)
    if replay is not None:
        return replay, True

    d = _row(conn, "SELECT * FROM rescue_dispatches WHERE id=?", (did,))
    if d is None:
        raise DomainError(404, "rescue_dispatch_not_found",
                          f"救援派工 {did} 不存在")
    if d["status"] == "dispatched":
        raise DomainError(
            409, "handover_before_takeover",
            "派工尚未被接管，不能交回；接管前如需取消请使用撤回",
            {"dispatch_no": d["dispatch_no"], "status": d["status"]})
    if d["status"] != "active":
        raise DomainError(
            409, "dispatch_closed",
            f"派工 {d['dispatch_no']} 已终态（{d['status']}），不能重复交回",
            {"dispatch_no": d["dispatch_no"], "status": d["status"]})

    team = resolve_team(conn, body)
    if team["id"] != d["team_id"]:
        assigned = _team_row(conn, d["team_id"])
        raise DomainError(
            403, "rescue_team_mismatch",
            f"只有被派出的救援队 {assigned['team_no']} 可以办理交回；"
            f"请求方是 {team['team_no']}",
            {"assigned_team_no": assigned["team_no"],
             "request_team_no": team["team_no"]})

    responder = (body.get("responder") or "").strip() \
        if isinstance(body.get("responder"), str) else ""
    if not responder:
        raise DomainError(400, "missing_fields",
                          "交回需要 responder（办理交回的队员姓名）")
    outcome = body.get("outcome")
    if outcome not in ("delivered", "returned"):
        raise DomainError(
            400, "bad_handover_outcome",
            "outcome 必须是 delivered（已交到接管方案指定出口）或 "
            "returned（未移动，在接管确认台交还训练员）")

    opt = _row(conn,
               "SELECT * FROM rescue_dispatch_options WHERE id=?",
               (d["chosen_option_id"],))
    if opt is None:
        raise DomainError(
            409, "dispatch_without_chosen_option",
            "接管记录缺少选中备选，无法交回")

    o = _row(conn, "SELECT * FROM orders WHERE id=?", (d["order_id"],))
    graph = version_graph(conn, o["route_version_id"])
    exit_ids = set(graph["exit_platform_ids"])
    now = conn.execute("SELECT datetime('now')").fetchone()[0]

    if outcome == "delivered":
        target = opt["exit_platform_id"]
        hp = body.get("platform_id")
        if hp is not None:
            hp = _require_int(hp, "platform_id")
            if hp != target:
                raise DomainError(
                    409, "handover_platform_mismatch",
                    "delivered 交回地点必须是接管方案指定的出口",
                    {"plan_exit_platform_id": target,
                     "given_platform_id": hp})
        end_reason = "handover_delivered_to_exit"
        conn.execute(
            """UPDATE orders SET position_id=?, pending_instruction_id=NULL,
                   status='completed', completed_at=? WHERE id=?""",
            (target, now, o["id"]))
    else:
        target = d["takeover_seen_platform_id"]
        hp = body.get("platform_id")
        if hp is not None:
            hp = _require_int(hp, "platform_id")
            if hp != target:
                raise DomainError(
                    409, "handover_platform_mismatch",
                    "returned 表示没有移动，交回地点必须是接管时确认的落脚台",
                    {"takeover_seen_platform_id": target,
                     "given_platform_id": hp})
        if target in exit_ids:
            end_reason = "handover_returned_at_exit"
            conn.execute(
                """UPDATE orders SET position_id=?, pending_instruction_id=NULL,
                       status='completed', completed_at=? WHERE id=?""",
                (target, now, o["id"]))
        else:
            end_reason = "handover_returned_to_platform"
            conn.execute(
                """UPDATE orders SET position_id=?, pending_instruction_id=NULL
                   WHERE id=?""", (target, o["id"]))

    note = body.get("note")
    note = note.strip() if isinstance(note, str) else note
    conn.execute(
        """UPDATE rescue_dispatches SET
             status='closed', handover_at=?, handover_request_no=?,
             handover_responder=?, handover_outcome=?, handover_platform_id=?,
             handover_note=?, closed_at=?, end_reason=?
           WHERE id=?""",
        (now, key, responder, outcome, target, note, now, end_reason, did))
    log_op(conn, "rescue_handover", "rescue_dispatch", did,
           f"{d['dispatch_no']} team={team['team_no']} responder={responder} "
           f"outcome={outcome} platform=#{target} order={o['order_no']} "
           f"order_status={'completed' if target in exit_ids else 'active'}")
    o2 = _row(conn, "SELECT * FROM orders WHERE id=?", (o["id"],))
    dj = dispatch_json(conn, did)
    payload = {"duplicated": False, "dispatch": dj,
               "order": order_json(conn, o2)}
    _store_request(conn, key, "handover", did, canon, payload)
    return payload, False


# ---------------------------------------------------------------------------
# 与训练指令回报状态机的衔接（由 domain.report_step 调用）
# ---------------------------------------------------------------------------

def maybe_accept_rescue_late_report(conn, iid: int, ins: dict, o: dict,
                                    result: str, body: dict,
                                    key: str | None) -> dict | None:
    """接管后才到达的旧训练回报：相符则留存不改单；不符拒绝。

    返回响应 dict 表示已由救援分支受理；返回 None 表示走原回报流程。
    仅当存在 active/closed 派工把该指令作为接管核实指令、且该指令尚无
    reports 行（调用方已确认）时拦截。
    """
    d = _row(
        conn,
        """SELECT * FROM rescue_dispatches
           WHERE source_instruction_id=? AND status IN ('active','closed')
           ORDER BY id DESC LIMIT 1""", (iid,))
    if d is None or d["verified_result"] is None:
        return None

    mapped = RESULT_TO_OUTCOME[result]
    if mapped != d["verified_result"]:
        raise DomainError(
            409, "conflicting_report",
            "该旧训练回报与救援接管时的核实记录不符；冲突回报拒绝，"
            "且不改动当前或后来的训练动作",
            {"instruction_id": iid, "instr_no": ins["instr_no"],
             "dispatch_no": d["dispatch_no"],
             "takeover_verified": d["verified_result"],
             "report_result": result})

    cur = conn.execute(
        "INSERT INTO reports (instruction_id, result, reporter, note, "
        "idempotency_key) VALUES (?,?,?,?,?)",
        (iid, result, body.get("reporter"), body.get("note"), key))
    rid = cur.lastrowid
    conn.execute(
        "UPDATE instructions SET status='reported', reported_at=datetime('now'), "
        "report_result=? WHERE id=?", (result, iid))
    log_op(conn, "report", "report", rid,
           f"instruction={ins['instr_no']} result={result} "
           f"rescue_late_matched dispatch={d['dispatch_no']} "
           "(留存为原指令回报，不改动训练位置)")
    return {
        "duplicated": False,
        "report": _row(conn, "SELECT * FROM reports WHERE id=?", (rid,)),
        "instruction": instruction_json(conn, iid),
        "order": order_json(conn, conn.execute(
            "SELECT * FROM orders WHERE id=?", (o["id"],)).fetchone()),
        "rescue_dispatch": dispatch_json(conn, d["id"]),
        "rescue_report": {
            "matched_takeover": True,
            "order_mutated": False,
            "message": "旧训练回报与接管记录相符，已作为原指令回报留存；"
                       "救援期间人员去向由派工决定，不改动训练动作"},
    }


def auto_close_on_exit_report(conn, oid: int, iid: int) -> None:
    """原回报确认到达出口并结单时，结束尚未接管的派工并释放资源。"""
    d = live_dispatch_for_order(conn, oid)
    if d is None or d["status"] != "dispatched":
        return
    o = _row(conn, "SELECT status FROM orders WHERE id=?", (oid,))
    if o is None or o["status"] != "completed":
        return
    now = conn.execute("SELECT datetime('now')").fetchone()[0]
    conn.execute(
        """UPDATE rescue_dispatches SET status='auto_closed', closed_at=?,
               end_reason='original_report_reached_exit' WHERE id=?""",
        (now, d["id"]))
    log_op(conn, "rescue_dispatch_auto_closed", "rescue_dispatch", d["id"],
           f"{d['dispatch_no']} 因指令 #{iid} 原回报确认到达出口而自动结束，"
           "队与全部备选装备释放")
