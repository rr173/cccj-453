"""家庭课包：购买批次登记、付费班扣课、退费与付款服务对账。

核心不变量（全部在单个 ``BEGIN IMMEDIATE`` 事务内检查 + 写入）
--------------------------------------------------------------
* 每笔已成功的付费班签到都有一条扣课回执（``session_debits``），且该家庭的
  全部扣课始终能被当时适用的批次课时**足额承担**（二分匹配可行性，见
  ``_max_covered``）。签到扣课与退款受理都以此为闸门，因此不变量归纳成立。
* 批次 B 可承担扣课 D，当且仅当：
  - B 在 D 发生时刻**已经登记**（``B.created_at <= D.occurred_at``；
    后来登记的批次即使可用时段追溯到过去，也不能承担此前的签到）；
  - D 的成员在 B 的适用成员内、D 的线路在 B 的适用线路内；
  - ``B.valid_from <= D.occurred_at < B.valid_to``（含起点、不含终点）。
* 批次可用课时 = 购买课时 − 已退成功课时 − 在途退款课时。在途课时不能承担
  新签到；只有确认退款失败才释放它们，确认成功则永久扣除。
* 扣课承担关系不固定：退款受理时允许在“当初就适用”的批次之间重分配，
  只要重分配后每笔扣课仍有着落（小林例子：甲退掉后改由乙承担）。

退款与外部付款服务
------------------
退款申请受理后状态为 ``pending``（在途）。``sync_refund`` 主动向独立的本地
模拟付款服务发起同步：HTTP 调用**不持有任何数据库事务**（等待付款服务期间
其他家庭照常签到/退款），拿到应答后在新的写事务里用
``UPDATE ... WHERE status='pending'`` 条件更新——进程重启、重复请求、
多个并发同步都只会结算一次，不会多退或多放课时。应答丢失/超时/无从确认时
退款保持 pending，财务可再次同步；付款服务对相同退款编号幂等，重发安全。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .db import log_op, write_tx
from .domain import DomainError, _row, _rows

SYNC_TIMEOUT_SECONDS = 5.0


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _now(conn) -> str:
    return conn.execute("SELECT datetime('now')").fetchone()[0]


def _parse_utc(value, field: str) -> str:
    from .booking import parse_utc  # 避免环导入：booking 在签到时回调本模块
    return parse_utc(value, field)


def family_row(conn, code: str) -> dict:
    row = _row(conn, "SELECT * FROM family_accounts WHERE code=?", (code,))
    if row is None:
        raise DomainError(404, "family_not_found", f"家庭账户 {code} 不存在")
    return row


# ---------------------------------------------------------------------------
# 家庭账户
# ---------------------------------------------------------------------------

def create_family(conn, body: dict) -> dict:
    code = (body.get("code") or "").strip() if isinstance(body.get("code"), str) else ""
    if not code:
        raise DomainError(400, "missing_fields", "需要家庭账户编号 code（非空字符串）")
    if _row(conn, "SELECT 1 FROM family_accounts WHERE code=?", (code,)):
        raise DomainError(409, "family_exists", f"家庭账户 {code} 已存在")
    cur = conn.execute("INSERT INTO family_accounts (code, name) VALUES (?,?)",
                       (code, body.get("name")))
    log_op(conn, "family_created", "family_account", cur.lastrowid, code)
    return family_json(conn, cur.lastrowid)


def list_families(conn) -> list[dict]:
    return [family_json(conn, r["id"])
            for r in _rows(conn, "SELECT id FROM family_accounts ORDER BY id")]


# ---------------------------------------------------------------------------
# 购买批次登记（原付款编号幂等）
# ---------------------------------------------------------------------------

def _validate_batch_body(conn, body: dict) -> dict:
    op_no = body.get("original_payment_no")
    if not isinstance(op_no, str) or not op_no.strip():
        raise DomainError(400, "missing_fields",
                          "需要 original_payment_no（原付款编号，非空字符串）")
    count = body.get("session_count")
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise DomainError(400, "bad_sessions", "session_count（课时数）必须是正整数")
    price = body.get("unit_price_cents")
    if isinstance(price, bool) or not isinstance(price, int) or price < 0:
        raise DomainError(400, "bad_price",
                          "unit_price_cents（每课时金额，分）必须是非负整数")
    members = body.get("member_codes")
    if not isinstance(members, list) or not members:
        raise DomainError(400, "missing_fields",
                          "member_codes 必须是非空的适用成员编号数组")
    if not all(isinstance(x, str) and x.strip() for x in members):
        raise DomainError(400, "bad_member", "适用成员编号必须是非空字符串")
    members = sorted({x.strip() for x in members})
    routes = body.get("route_ids")
    if not isinstance(routes, list) or not routes:
        raise DomainError(400, "missing_fields",
                          "route_ids 必须是非空的适用线路 id 数组")
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in routes):
        raise DomainError(400, "bad_route", "route_ids 必须是整数线路 id")
    routes = sorted(set(routes))
    for rid in routes:
        if not _row(conn, "SELECT 1 FROM routes WHERE id=?", (rid,)):
            raise DomainError(404, "route_not_found", f"线路 {rid} 不存在")
    valid_from = _parse_utc(body.get("valid_from"), "valid_from")
    valid_to = _parse_utc(body.get("valid_to"), "valid_to")
    if not valid_from < valid_to:
        raise DomainError(400, "bad_time",
                          "valid_from 必须早于 valid_to（含起点、不含终点）")
    return {"original_payment_no": op_no.strip(), "session_count": count,
            "unit_price_cents": price, "member_codes": members,
            "route_ids": routes, "valid_from": valid_from, "valid_to": valid_to}


def _batch_content(conn, batch_id: int) -> dict:
    b = _row(conn, "SELECT * FROM purchase_batches WHERE id=?", (batch_id,))
    return {
        "original_payment_no": b["original_payment_no"],
        "session_count": b["session_count"],
        "unit_price_cents": b["unit_price_cents"],
        "member_codes": sorted(r["member_code"] for r in _rows(
            conn, "SELECT member_code FROM purchase_batch_members WHERE batch_id=?",
            (batch_id,))),
        "route_ids": sorted(r["route_id"] for r in _rows(
            conn, "SELECT route_id FROM purchase_batch_routes WHERE batch_id=?",
            (batch_id,))),
        "valid_from": b["valid_from"],
        "valid_to": b["valid_to"],
    }


def register_batch(conn, family_code: str, body: dict) -> tuple[bool, dict]:
    """登记购买批次。返回 (created, view)；同编号同内容重送取回原登记。"""
    family = family_row(conn, family_code)
    spec = _validate_batch_body(conn, body)
    existing = _row(conn, "SELECT id FROM purchase_batches WHERE original_payment_no=?",
                    (spec["original_payment_no"],))
    if existing is not None:
        current = _batch_content(conn, existing["id"])
        if current == spec:
            return False, batch_json(conn, existing["id"])
        raise DomainError(
            409, "payment_no_conflict",
            f"原付款编号 {spec['original_payment_no']} 已登记且内容不一致，拒绝覆盖",
            {"existing": current, "rejected": spec})
    cur = conn.execute(
        """INSERT INTO purchase_batches
           (batch_no, family_id, original_payment_no, session_count,
            unit_price_cents, valid_from, valid_to)
           VALUES ('',?,?,?,?,?,?)""",
        (family["id"], spec["original_payment_no"], spec["session_count"],
         spec["unit_price_cents"], spec["valid_from"], spec["valid_to"]))
    bid = cur.lastrowid
    conn.execute("UPDATE purchase_batches SET batch_no=? WHERE id=?",
                 (f"PB-{bid:04d}", bid))
    for code in spec["member_codes"]:
        conn.execute(
            "INSERT INTO purchase_batch_members (batch_id, member_code) VALUES (?,?)",
            (bid, code))
    for rid in spec["route_ids"]:
        conn.execute(
            "INSERT INTO purchase_batch_routes (batch_id, route_id) VALUES (?,?)",
            (bid, rid))
    log_op(conn, "batch_registered", "purchase_batch", bid,
           f"PB-{bid:04d} family={family['code']} "
           f"pay={spec['original_payment_no']} sessions={spec['session_count']}")
    return True, batch_json(conn, bid)


# ---------------------------------------------------------------------------
# 承担可行性：全部扣课能否被当时适用的批次课时足额覆盖（二分匹配）
# ---------------------------------------------------------------------------

def _family_batches(conn, family_id: int) -> list[dict]:
    """该家庭全部批次，附可用课时（购买 − 已退成功 − 在途）与适用范围。"""
    out = []
    for b in _rows(conn,
                   "SELECT * FROM purchase_batches WHERE family_id=? ORDER BY id",
                   (family_id,)):
        refunded = conn.execute(
            "SELECT COALESCE(SUM(sessions),0) AS n FROM refunds "
            "WHERE batch_id=? AND status='success'", (b["id"],)).fetchone()["n"]
        inflight = conn.execute(
            "SELECT COALESCE(SUM(sessions),0) AS n FROM refunds "
            "WHERE batch_id=? AND status='pending'", (b["id"],)).fetchone()["n"]
        out.append({
            **b,
            "refunded_sessions": int(refunded),
            "inflight_sessions": int(inflight),
            "available_sessions": b["session_count"] - int(refunded) - int(inflight),
            "member_set": {r["member_code"] for r in _rows(
                conn, "SELECT member_code FROM purchase_batch_members WHERE batch_id=?",
                (b["id"],))},
            "route_set": {r["route_id"] for r in _rows(
                conn, "SELECT route_id FROM purchase_batch_routes WHERE batch_id=?",
                (b["id"],))},
        })
    return out


def _family_debits(conn, family_id: int) -> list[dict]:
    return _rows(conn,
                 "SELECT * FROM session_debits WHERE family_id=? ORDER BY id",
                 (family_id,))


def _batch_can_cover(batch: dict, debit: dict) -> bool:
    """批次在扣课发生时刻已登记、适用该成员与线路、且在有效时段内。"""
    if batch["created_at"] > debit["occurred_at"]:
        return False
    if debit["member_code"] not in batch["member_set"]:
        return False
    if debit["route_id"] not in batch["route_set"]:
        return False
    return batch["valid_from"] <= debit["occurred_at"] < batch["valid_to"]


def _max_covered(debits: list[dict], batches: list[dict], caps: list[int]) -> int:
    """最多能安排承担的扣课笔数（批次 j 至多承担 caps[j] 笔）。"""
    cand: list[list[int]] = []
    for d in debits:
        cand.append([j for j, b in enumerate(batches)
                     if caps[j] > 0 and _batch_can_cover(b, d)])
    assign: list[list[int]] = [[] for _ in batches]  # 批次 -> 承担的扣课下标

    def augment(di: int, seen: set[int]) -> bool:
        for bj in cand[di]:
            if bj in seen:
                continue
            seen.add(bj)
            lst = assign[bj]
            if len(lst) < caps[bj]:
                lst.append(di)
                return True
            # 尝试把已占用该批次的另一笔扣课改派到别的批次（重分配）
            for other in list(lst):
                if augment(other, seen):
                    lst.remove(other)
                    lst.append(di)
                    return True
        return False

    total = 0
    for di in range(len(debits)):
        if augment(di, set()):
            total += 1
    return total


def _coverage_ok(debits: list[dict], batches: list[dict], caps: list[int]) -> bool:
    return _max_covered(debits, batches, caps) == len(debits)


def _family_coverage_ok(conn, family_id: int) -> bool:
    batches = _family_batches(conn, family_id)
    debits = _family_debits(conn, family_id)
    return _coverage_ok(debits, batches,
                        [b["available_sessions"] for b in batches])


def max_refundable_now(conn, family_id: int, batch_id: int) -> int:
    """在当前承诺（全部扣课 + 其他批次已退/在途）下，该批最多还可申请退的课时数。"""
    batches = _family_batches(conn, family_id)
    debits = _family_debits(conn, family_id)
    idx = next((i for i, b in enumerate(batches) if b["id"] == batch_id), None)
    if idx is None:
        return 0
    avail = batches[idx]["available_sessions"]
    if avail <= 0:
        return 0

    def ok(keep: int) -> bool:
        caps = [b["available_sessions"] for b in batches]
        caps[idx] = keep
        return _coverage_ok(debits, batches, caps)

    # 找最小必须保留的课时数（单调：留得越多越可行）
    lo, hi = 0, avail
    while lo < hi:
        mid = (lo + hi) // 2
        if ok(mid):
            hi = mid
        else:
            lo = mid + 1
    return avail - lo


# ---------------------------------------------------------------------------
# 付费班签到扣课（与签到、发训练单同事务；失败整体回滚可再试）
# ---------------------------------------------------------------------------

def debit_for_checkin(conn, *, checkin_id: int, family_id: int,
                      member_code: str, route_id: int) -> dict:
    """为刚办成的签到登记一课时扣课；无可承担课时则抛错整体回滚。"""
    occurred = _now(conn)  # 服务端首次办成该次签到的时刻
    cur = conn.execute(
        """INSERT INTO session_debits
           (debit_no, family_id, checkin_id, member_code, route_id, occurred_at)
           VALUES ('',?,?,?,?,?)""",
        (family_id, checkin_id, member_code, route_id, occurred))
    did = cur.lastrowid
    conn.execute("UPDATE session_debits SET debit_no=? WHERE id=?",
                 (f"DB-{did:04d}", did))
    if not _family_coverage_ok(conn, family_id):
        raise DomainError(
            409, "no_usable_sessions",
            "该家庭没有可承担本次扣课的课时：需要当时已登记、适用该成员与线路、"
            "在有效时段内且仍有可用课时的批次（在途退款课时不可用）",
            {"family_id": family_id, "member_code": member_code,
             "route_id": route_id, "occurred_at": occurred})
    log_op(conn, "session_debited", "session_debit", did,
           f"DB-{did:04d} family={family_id} member={member_code} route={route_id}")
    return debit_json(conn, did)


def debit_for_checkin_row(conn, checkin_id: int) -> dict | None:
    row = _row(conn, "SELECT id FROM session_debits WHERE checkin_id=?",
               (checkin_id,))
    return debit_json(conn, row["id"]) if row else None


# ---------------------------------------------------------------------------
# 退款申请（request_no 幂等）与同步
# ---------------------------------------------------------------------------

def apply_refund(conn, body: dict) -> tuple[bool, dict]:
    """受理退款申请。返回 (created, view)；同请求号同内容重送取回原申请。"""
    request_no = body.get("request_no")
    if not isinstance(request_no, str) or not request_no.strip():
        raise DomainError(400, "missing_fields", "需要 request_no（退款请求号）")
    request_no = request_no.strip()
    op_no = body.get("original_payment_no")
    if not isinstance(op_no, str) or not op_no.strip():
        raise DomainError(400, "missing_fields",
                          "需要 original_payment_no（指定退哪一笔原付款）")
    op_no = op_no.strip()
    sessions = body.get("sessions")
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions <= 0:
        raise DomainError(400, "bad_sessions", "sessions（欲退的完整课时数）必须是正整数")

    existing = _row(conn, "SELECT id FROM refunds WHERE request_no=?", (request_no,))
    if existing is not None:
        cur = refund_json(conn, existing["id"])
        if cur["original_payment_no"] == op_no and cur["sessions"] == sessions:
            return False, cur
        raise DomainError(
            409, "refund_request_conflict",
            f"请求号 {request_no} 已对应另一笔退款申请，内容冲突拒绝",
            {"existing": {"original_payment_no": cur["original_payment_no"],
                          "sessions": cur["sessions"],
                          "refund_no": cur["refund_no"]},
             "rejected": {"original_payment_no": op_no, "sessions": sessions}})

    batch = _row(conn, "SELECT * FROM purchase_batches WHERE original_payment_no=?",
                 (op_no,))
    if batch is None:
        raise DomainError(404, "payment_not_found",
                          f"原付款编号 {op_no} 没有对应的购买批次")
    family_id = batch["family_id"]
    batches = _family_batches(conn, family_id)
    debits = _family_debits(conn, family_id)
    idx = next(i for i, b in enumerate(batches) if b["id"] == batch["id"])
    avail = batches[idx]["available_sessions"]
    if sessions > avail:
        raise DomainError(
            409, "refund_exceeds_available",
            f"该批当前最多可退 {avail} 课时（购买 "
            f"{batches[idx]['session_count']} − 已退 "
            f"{batches[idx]['refunded_sessions']} − 在途 "
            f"{batches[idx]['inflight_sessions']}），申请 {sessions} 课时超出",
            {"batch_no": batch["batch_no"], "available_sessions": avail,
             "refunded_sessions": batches[idx]["refunded_sessions"],
             "inflight_sessions": batches[idx]["inflight_sessions"]})
    caps = [b["available_sessions"] for b in batches]
    caps[idx] -= sessions
    if not _coverage_ok(debits, batches, caps):
        raise DomainError(
            409, "refund_not_coverable",
            "扣除这些课时后，该家庭已发生的扣课无法在当初适用的批次间足额承担，"
            "不能受理该退款（可减小课时数或先补足其他批次）",
            {"batch_no": batch["batch_no"], "requested_sessions": sessions,
             "family_debits": len(debits),
             "max_refundable_now": max_refundable_now(conn, family_id, batch["id"])})

    amount = sessions * batch["unit_price_cents"]
    cur = conn.execute(
        """INSERT INTO refunds
           (refund_no, request_no, family_id, batch_id, original_payment_no,
            sessions, amount_cents)
           VALUES ('',?,?,?,?,?,?)""",
        (request_no, family_id, batch["id"], op_no, sessions, amount))
    rid = cur.lastrowid
    conn.execute("UPDATE refunds SET refund_no=? WHERE id=?", (f"RF-{rid:04d}", rid))
    log_op(conn, "refund_requested", "refund", rid,
           f"RF-{rid:04d} req={request_no} batch={batch['batch_no']} "
           f"sessions={sessions} amount={amount}")
    return True, refund_json(conn, rid)


def _call_payment_service(pay_url: str, payload: dict) -> tuple[str, str | None, str | None]:
    """向模拟付款服务同步一笔退款。

    返回 (outcome, terminal_status, error)：
    outcome ∈ processing/success/failed/unconfirmed/rejected。
    任何无从确认的情况都返回 unconfirmed（退款保持 pending，可再次同步）。
    """
    url = pay_url.rstrip("/") + "/api/pay/refunds"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=SYNC_TIMEOUT_SECONDS) as resp:
            try:
                body = json.loads(resp.read().decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                return "unconfirmed", None, f"应答不是合法 JSON: {e}"
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8")[:300]
        except Exception:  # noqa: BLE001
            detail = ""
        return "rejected", None, f"付款服务拒绝（HTTP {e.code}）: {detail}"
    except Exception as e:  # 超时 / 连接重置 / 应答丢失等，一律无从确认
        return "unconfirmed", None, f"{type(e).__name__}: {e}"
    if not isinstance(body, dict) or body.get("refund_no") != payload["refund_no"]:
        return "unconfirmed", None, "应答内容与请求不符，无从确认"
    status = body.get("status")
    if status not in ("processing", "success", "failed"):
        return "unconfirmed", None, f"应答状态无法确认: {status!r}"
    return status, (status if status != "processing" else None), None


def sync_refund(conn, refund_id: int, pay_url: str | None) -> dict:
    """主动同步一笔在途退款；本函数自行管理事务（HTTP 调用不持锁）。"""
    r = _row(conn, "SELECT * FROM refunds WHERE id=?", (refund_id,))
    if r is None:
        raise DomainError(404, "refund_not_found", f"退款申请 {refund_id} 不存在")
    if r["status"] != "pending":
        # 终态不再变化：重复同步直接取回现状，不再打扰付款服务。
        return {"outcome": f"already_{r['status']}",
                "refund": refund_json(conn, refund_id)}
    if not pay_url:
        raise DomainError(503, "payment_not_configured",
                          "馆方服务未配置模拟付款服务地址"
                          "（--pay-url 或 CLIMBGYM_PAY_URL）")

    payload = {"refund_no": r["refund_no"],
               "original_payment_no": r["original_payment_no"],
               "amount_cents": r["amount_cents"]}
    outcome, terminal, error = _call_payment_service(pay_url, payload)

    with write_tx(conn):
        conn.execute(
            "UPDATE refunds SET sync_count=sync_count+1, "
            "last_sync_at=datetime('now'), last_error=? WHERE id=?",
            (error, refund_id))
        if terminal is not None:
            # 条件更新：只有仍 pending 才结算——并发/重试/重启后不会多退多放。
            cur = conn.execute(
                "UPDATE refunds SET status=?, resolved_at=datetime('now') "
                "WHERE id=? AND status='pending'", (terminal, refund_id))
            if cur.rowcount:
                log_op(conn, f"refund_{terminal}", "refund", refund_id,
                       f"{r['refund_no']} -> {terminal}")
    return {"outcome": outcome, "error": error,
            "refund": refund_json(conn, refund_id)}


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------

def batch_json(conn, batch_id: int, *, with_refundable: bool = True) -> dict:
    b = _row(conn, "SELECT * FROM purchase_batches WHERE id=?", (batch_id,))
    if b is None:
        raise DomainError(404, "batch_not_found", f"购买批次 {batch_id} 不存在")
    fam = _row(conn, "SELECT * FROM family_accounts WHERE id=?", (b["family_id"],))
    content = _batch_content(conn, batch_id)
    sums = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='success' THEN sessions END),0) AS ok, "
        "       COALESCE(SUM(CASE WHEN status='pending' THEN sessions END),0) AS ing "
        "FROM refunds WHERE batch_id=?", (batch_id,)).fetchone()
    refunded, inflight = int(sums["ok"]), int(sums["ing"])
    remaining = b["session_count"] - refunded - inflight
    view = {
        "batch_id": b["id"], "batch_no": b["batch_no"],
        "family_id": b["family_id"], "family_code": fam["code"],
        "original_payment_no": b["original_payment_no"],
        "session_count": b["session_count"],
        "unit_price_cents": b["unit_price_cents"],
        "member_codes": content["member_codes"],
        "route_ids": content["route_ids"],
        "valid_from": b["valid_from"], "valid_to": b["valid_to"],
        "registered_at": b["created_at"],
        "refunded_sessions": refunded,     # 已退（确认成功，永久扣除）
        "inflight_sessions": inflight,     # 在途（退款确认中，冻结）
        "remaining_sessions": remaining,   # 未因退款销掉的课时（购买−已退−在途）
    }
    if with_refundable:
        # 在当前承诺下该批最多还可申请退的课时数；committed 即被已发生
        # 扣课锁定、当前不能退的课时数。
        refundable = max_refundable_now(conn, b["family_id"], batch_id)
        view["max_refundable_now"] = refundable
        view["committed_sessions"] = remaining - refundable
    return view


def debit_json(conn, debit_id: int) -> dict:
    d = _row(conn, "SELECT * FROM session_debits WHERE id=?", (debit_id,))
    if d is None:
        raise DomainError(404, "debit_not_found", f"扣课回执 {debit_id} 不存在")
    chk = _row(conn, "SELECT * FROM checkins WHERE id=?", (d["checkin_id"],))
    s = _row(conn, "SELECT * FROM sessions WHERE id=?", (chk["session_id"],))
    rt = _row(conn, "SELECT * FROM routes WHERE id=?", (d["route_id"],))
    return {
        "debit_id": d["id"], "debit_no": d["debit_no"],
        "family_id": d["family_id"],
        "checkin_id": d["checkin_id"], "checkin_no": chk["checkin_no"],
        "member_code": d["member_code"],
        "route_id": d["route_id"],
        "route_code": rt["code"] if rt else None,
        "occurred_at": d["occurred_at"],
        "order_id": chk["order_id"],
        "session_id": s["id"], "session_no": s["session_no"],
    }


def refund_json(conn, refund_id: int) -> dict:
    r = _row(conn, "SELECT * FROM refunds WHERE id=?", (refund_id,))
    if r is None:
        raise DomainError(404, "refund_not_found", f"退款申请 {refund_id} 不存在")
    fam = _row(conn, "SELECT * FROM family_accounts WHERE id=?", (r["family_id"],))
    b = _row(conn, "SELECT * FROM purchase_batches WHERE id=?", (r["batch_id"],))
    return {
        "refund_id": r["id"], "refund_no": r["refund_no"],
        "request_no": r["request_no"],
        "family_id": r["family_id"], "family_code": fam["code"],
        "batch_id": r["batch_id"], "batch_no": b["batch_no"],
        "original_payment_no": r["original_payment_no"],
        "sessions": r["sessions"], "amount_cents": r["amount_cents"],
        "status": r["status"],
        "sync_count": r["sync_count"], "last_error": r["last_error"],
        "created_at": r["created_at"], "last_sync_at": r["last_sync_at"],
        "resolved_at": r["resolved_at"],
    }


def list_refunds(conn, *, family_id: int | None = None,
                 status: str | None = None) -> list[dict]:
    where, args = [], []
    if family_id is not None:
        where.append("family_id=?")
        args.append(family_id)
    if status is not None:
        where.append("status=?")
        args.append(status)
    sql = "SELECT id FROM refunds"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id"
    return [refund_json(conn, r["id"]) for r in _rows(conn, sql, tuple(args))]


def family_json(conn, family_id: int) -> dict:
    """账户查询：已扣课回执、每批已退/在途/最多还可退、退款申请进度。"""
    fam = _row(conn, "SELECT * FROM family_accounts WHERE id=?", (family_id,))
    if fam is None:
        raise DomainError(404, "family_not_found", f"家庭账户 {family_id} 不存在")
    batches = [batch_json(conn, r["id"])
               for r in _rows(conn,
                              "SELECT id FROM purchase_batches WHERE family_id=? "
                              "ORDER BY id", (family_id,))]
    debits = [debit_json(conn, r["id"])
              for r in _rows(conn,
                             "SELECT id FROM session_debits WHERE family_id=? "
                             "ORDER BY id", (family_id,))]
    refunds = list_refunds(conn, family_id=family_id)
    return {
        "family_id": fam["id"], "code": fam["code"], "name": fam["name"],
        "created_at": fam["created_at"], "server_now": _now(conn),
        "totals": {
            "purchased_sessions": sum(b["session_count"] for b in batches),
            "refunded_sessions": sum(b["refunded_sessions"] for b in batches),
            "inflight_sessions": sum(b["inflight_sessions"] for b in batches),
            "remaining_sessions": sum(b["remaining_sessions"] for b in batches),
            "committed_sessions": sum(b["committed_sessions"] for b in batches),
            "debited_sessions": len(debits),
        },
        "batches": batches,
        "debits": debits,
        "refunds": refunds,
    }
