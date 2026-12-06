"""独立的本地模拟付款服务（不接任何真实支付）。

单独进程、单独 SQLite 库，与馆方服务互不知晓对方的库：

    python3 -m climbgym.paysim --db ./paysim.db --port 8100 --settle-ms 600

对外契约
--------
* ``POST /api/pay/refunds``  body ``{refund_no, original_payment_no, amount_cents}``
  - 相同 ``refund_no`` + 相同参数：**只处理一次**，重复请求返回该笔当前状态；
  - 相同 ``refund_no`` 但参数冲突：``409 refund_param_conflict``；
  - 状态机：``processing`` → ``success`` / ``failed``，终态不再变化；
  - 新退款在创建后 ``settle_ms`` 毫秒内处于 ``processing``，之后进入终态。
* ``GET /api/pay/refunds`` / ``GET /api/pay/refunds/{refund_no}``：台账查询（对账）。
* ``GET /api/health``。

测试/演示控制端点（下划线前缀，模拟真实环境里的异常与脚本化结果）
-----------------------------------------------------------------
* ``POST /_control/drop``    ``{count: N}``：接下来 N 次退款请求**照常处理并
  落库**，但不发送应答直接断开连接——模拟“退款已到账但首个应答丢失”。
* ``POST /_control/outcome`` ``{refund_no? 或 original_payment_no?, terminal:
  "success"|"failed"}``：脚本化之后创建的退款的终态（默认 success）。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_refunds (
    id                  INTEGER PRIMARY KEY,
    refund_no           TEXT NOT NULL UNIQUE,
    original_payment_no TEXT NOT NULL,
    amount_cents        INTEGER NOT NULL,
    terminal            TEXT NOT NULL DEFAULT 'success'
                            CHECK (terminal IN ('success', 'failed')),
    created_ts          REAL NOT NULL,      -- unix 秒（带毫秒）
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    request_count       INTEGER NOT NULL DEFAULT 0
);
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


class _State:
    """进程内控制状态（不落库）：丢应答计数与脚本化终态。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.drop_next = 0
        self.script_by_refund_no: dict[str, str] = {}
        self.script_by_payment_no: dict[str, str] = {}

    def take_drop(self) -> bool:
        with self.lock:
            if self.drop_next > 0:
                self.drop_next -= 1
                return True
            return False

    def scripted_terminal(self, refund_no: str, payment_no: str) -> str:
        with self.lock:
            if refund_no in self.script_by_refund_no:
                return self.script_by_refund_no[refund_no]
            return self.script_by_payment_no.get(payment_no, "success")


class PaySimHandler(BaseHTTPRequestHandler):
    DB_PATH: str = "paysim.db"
    SETTLE_MS: int = 500
    STATE: _State = _State()
    server_version = "ClimbGymPaySim/1.0"
    daemon_threads = True

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("CLIMBGYM_VERBOSE"):
            sys.stderr.write("[paysim] %s - %s\n" % (self.address_string(),
                                                      fmt % args))

    # -- plumbing -----------------------------------------------------------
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

    def _drop_without_response(self) -> None:
        """处理完毕但假装应答在路上丢失：直接断开，不发任何字节。"""
        self.close_connection = True
        try:
            self.connection.shutdown(2)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    # -- domain -------------------------------------------------------------
    def _status_of(self, row: sqlite3.Row) -> str:
        if time.time() < row["created_ts"] + self.SETTLE_MS / 1000.0:
            return "processing"
        return row["terminal"]

    def _view(self, row: sqlite3.Row) -> dict:
        return {"refund_no": row["refund_no"],
                "original_payment_no": row["original_payment_no"],
                "amount_cents": row["amount_cents"],
                "status": self._status_of(row),
                "created_at": row["created_at"],
                "request_count": row["request_count"]}

    def _handle_refund_request(self, body: dict) -> tuple[int, dict]:
        refund_no = body.get("refund_no")
        payment_no = body.get("original_payment_no")
        amount = body.get("amount_cents")
        if not isinstance(refund_no, str) or not refund_no.strip():
            return 400, {"error": {"code": "bad_body",
                                   "message": "需要 refund_no（退款编号）"}}
        if not isinstance(payment_no, str) or not payment_no.strip():
            return 400, {"error": {"code": "bad_body",
                                   "message": "需要 original_payment_no"}}
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            return 400, {"error": {"code": "bad_body",
                                   "message": "amount_cents 必须是非负整数（分）"}}
        refund_no = refund_no.strip()
        payment_no = payment_no.strip()

        conn = _connect(self.DB_PATH)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM pay_refunds WHERE refund_no=?",
                (refund_no,)).fetchone()
            if row is None:
                terminal = self.STATE.scripted_terminal(refund_no, payment_no)
                conn.execute(
                    """INSERT INTO pay_refunds
                       (refund_no, original_payment_no, amount_cents,
                        terminal, created_ts, request_count)
                       VALUES (?,?,?,?,?,1)""",
                    (refund_no, payment_no, amount, terminal, time.time()))
                row = conn.execute(
                    "SELECT * FROM pay_refunds WHERE refund_no=?",
                    (refund_no,)).fetchone()
                conn.execute("COMMIT")
                return 201, self._view(row)
            # 相同退款编号：参数必须一致，否则拒绝；一致则只报当前状态。
            if row["original_payment_no"] != payment_no or \
                    row["amount_cents"] != amount:
                conn.execute("COMMIT")
                return 409, {"error": {
                    "code": "refund_param_conflict",
                    "message": f"退款编号 {refund_no} 已存在且参数不一致",
                    "details": {"existing": {
                        "original_payment_no": row["original_payment_no"],
                        "amount_cents": row["amount_cents"]}}}}
            conn.execute(
                "UPDATE pay_refunds SET request_count=request_count+1 WHERE id=?",
                (row["id"],))
            row = conn.execute(
                "SELECT * FROM pay_refunds WHERE id=?", (row["id"],)).fetchone()
            conn.execute("COMMIT")
            return 200, self._view(row)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # -- routing ------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        conn = _connect(self.DB_PATH)
        try:
            if path == "/api/health":
                n = conn.execute("SELECT COUNT(*) FROM pay_refunds").fetchone()[0]
                self._send_json(200, {"status": "ok", "service": "paysim",
                                      "refunds": n,
                                      "settle_ms": self.SETTLE_MS})
                return
            if path == "/api/pay/refunds":
                rows = conn.execute(
                    "SELECT * FROM pay_refunds ORDER BY id").fetchall()
                self._send_json(200, {"refunds": [self._view(r) for r in rows]})
                return
            prefix = "/api/pay/refunds/"
            if path.startswith(prefix):
                no = urllib.parse.unquote(path[len(prefix):])
                row = conn.execute(
                    "SELECT * FROM pay_refunds WHERE refund_no=?",
                    (no,)).fetchone()
                if row is None:
                    self._send_json(404, {"error": {"code": "refund_not_found",
                                                    "message": f"无此退款 {no}"}})
                else:
                    self._send_json(200, self._view(row))
                return
            self._send_json(404, {"error": {"code": "not_found",
                                            "message": f"无此路由: GET {path}"}})
        finally:
            conn.close()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/_control/drop":
            count = body.get("count", 1)
            if not isinstance(count, int) or count < 0:
                self._send_json(400, {"error": {"code": "bad_body",
                                                "message": "count 必须是非负整数"}})
                return
            with self.STATE.lock:
                self.STATE.drop_next += count
                pending = self.STATE.drop_next
            self._send_json(200, {"ok": True, "will_drop_next": pending})
            return

        if path == "/_control/outcome":
            terminal = body.get("terminal")
            if terminal not in ("success", "failed"):
                self._send_json(400, {"error": {
                    "code": "bad_body",
                    "message": "terminal 必须是 success 或 failed"}})
                return
            rno = body.get("refund_no")
            pno = body.get("original_payment_no")
            if not rno and not pno:
                self._send_json(400, {"error": {
                    "code": "bad_body",
                    "message": "需要 refund_no 或 original_payment_no"}})
                return
            with self.STATE.lock:
                if rno:
                    self.STATE.script_by_refund_no[str(rno)] = terminal
                if pno:
                    self.STATE.script_by_payment_no[str(pno)] = terminal
            self._send_json(200, {"ok": True, "terminal": terminal,
                                  "refund_no": rno, "original_payment_no": pno})
            return

        if path == "/api/pay/refunds":
            status, payload = self._handle_refund_request(body)
            if self.STATE.take_drop():
                # 已处理并落库，但应答“丢失”：调用方只能稍后重发同一编号对账。
                sys.stderr.write(
                    f"[paysim] 按控制端点要求丢弃本次应答"
                    f"（refund_no={body.get('refund_no')}，状态已落库）\n")
                self._drop_without_response()
                return
            self._send_json(status, payload)
            return

        self._send_json(404, {"error": {"code": "not_found",
                                        "message": f"无此路由: POST {path}"}})


def make_server(db_path: str, host: str = "127.0.0.1", port: int = 0,
                settle_ms: int = 500) -> ThreadingHTTPServer:
    conn = _connect(db_path)
    conn.executescript(SCHEMA)
    conn.close()
    handler = type("BoundPaySimHandler", (PaySimHandler,),
                   {"DB_PATH": str(db_path), "SETTLE_MS": int(settle_ms),
                    "STATE": _State()})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ClimbGym 本地模拟付款服务")
    parser.add_argument("--db", default=os.environ.get("PAYSIM_DB", "paysim.db"))
    parser.add_argument("--host", default=os.environ.get("PAYSIM_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PAYSIM_PORT", "8100")))
    parser.add_argument("--settle-ms", type=int,
                        default=int(os.environ.get("PAYSIM_SETTLE_MS", "500")),
                        help="新退款保持 processing 的毫秒数，之后进入终态")
    args = parser.parse_args(argv)
    httpd = make_server(args.db, args.host, args.port, args.settle_ms)
    host, port = httpd.server_address[:2]
    print(f"模拟付款服务 listening on http://{host}:{port}  "
          f"(db={args.db}, settle_ms={args.settle_ms})")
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
