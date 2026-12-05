"""跨合同配货领域服务。

把销售合同的按合同编号批量分配、分配签收回执、收购商逐条签收、
收获工作台凭签收凭据分车装车出库、回执重发、余量释放与整笔改约
统一到一套带重量台账的领域模型中。

重量单位统一为 kg，内部保留三位小数；所有写操作在
``BEGIN IMMEDIATE`` 事务内完成“读取余额 -> 校验 -> 扣减/登记”，
并配合进程内可重入锁与唯一约束，保证：

* 同一批次的配货总量永远不超过批次总重量；
* 并发/重复提交不能让同一个合同在同一批次重复消耗余量；
* 已签收、已出库的重量不可能因批量失败或回执重发被并回可售余量；
* 查询接口返回的重量与台账实际扣减逐项对得上。
"""
from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.store import store

KG_EPS = 1e-6


class AllocationError(Exception):
    """业务规则错误：路由层统一转成 ``{ok: false, message}``。"""


def now_ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def round_kg(value: float | int | str | None) -> float:
    """重量归一化到 0.001kg，避免浮点累加误差。"""
    if value is None or value == "":
        return 0.0
    return round(float(value) + 0.0, 3)


def parse_kg(value: Any, field: str = "重量") -> float:
    """接受数字或 ``"500kg"`` 这类带单位文本，返回正数 kg。"""
    if value is None or value == "":
        raise AllocationError(f"{field}不能为空")
    if isinstance(value, bool):
        raise AllocationError(f"{field}必须是正数")
    if isinstance(value, (int, float)):
        kg = float(value)
    else:
        text = str(value).replace(",", "").strip()
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        if not match:
            raise AllocationError(f"{field}无法识别：{value}")
        kg = float(match.group())
    kg = round_kg(kg)
    if kg <= 0:
        raise AllocationError(f"{field}必须大于 0")
    return kg


# 题目给定的标准冲突场景：H8=900kg，S1=500、S2=400、S3=100，
# 三份合同对应三个不同收购商，合同与收购商的对应关系在台账中固化。
CANONICAL_BATCH: dict[str, Any] = {
    "code": "H8",
    "name": "H8 收获批次（跨合同配货）",
    "total_kg": 900.0,
    "harvest_ref": "H8",
}

CANONICAL_CONTRACTS: list[dict[str, Any]] = [
    {"code": "S1", "buyer": "厦门水产集团", "variety": "大黄鱼", "demand_kg": 500.0},
    {"code": "S2", "buyer": "福州远洋渔业", "variety": "大黄鱼", "demand_kg": 400.0},
    {"code": "S3", "buyer": "上海水产批发", "variety": "大黄鱼", "demand_kg": 100.0},
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alloc_batch (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    total_kg REAL NOT NULL,
    harvest_ref TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alloc_contract (
    code TEXT PRIMARY KEY,
    buyer TEXT NOT NULL,
    variety TEXT DEFAULT '',
    demand_kg REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alloc_submission (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_code TEXT NOT NULL,
    client_ref TEXT UNIQUE,
    operator TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    ok_count INTEGER NOT NULL DEFAULT 0,
    partial_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS alloc_item (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id INTEGER NOT NULL,
    batch_code TEXT NOT NULL,
    contract_code TEXT NOT NULL,
    buyer TEXT NOT NULL,
    variety TEXT DEFAULT '',
    requested_kg REAL NOT NULL,
    allocated_kg REAL NOT NULL DEFAULT 0,
    shortage_kg REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    fail_reason TEXT DEFAULT '',
    receipt_no TEXT UNIQUE,
    resend_count INTEGER NOT NULL DEFAULT 0,
    signed_kg REAL NOT NULL DEFAULT 0,
    shipped_kg REAL NOT NULL DEFAULT 0,
    released_kg REAL NOT NULL DEFAULT 0,
    rescheduled_kg REAL NOT NULL DEFAULT 0,
    reschedule_target TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(submission_id, contract_code)
);
CREATE INDEX IF NOT EXISTS idx_alloc_item_batch ON alloc_item(batch_code);
CREATE INDEX IF NOT EXISTS idx_alloc_item_contract ON alloc_item(contract_code);
CREATE TABLE IF NOT EXISTS alloc_signoff (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    receipt_no TEXT NOT NULL,
    contract_code TEXT NOT NULL,
    buyer TEXT NOT NULL,
    kg REAL NOT NULL,
    signer TEXT DEFAULT '',
    proof_no TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alloc_shipment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ship_no TEXT UNIQUE NOT NULL,
    item_id INTEGER NOT NULL,
    receipt_no TEXT NOT NULL,
    contract_code TEXT NOT NULL,
    buyer TEXT NOT NULL,
    kg REAL NOT NULL,
    truck_no TEXT DEFAULT '',
    driver TEXT DEFAULT '',
    operator TEXT DEFAULT '',
    proof_no TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alloc_reschedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_no TEXT UNIQUE NOT NULL,
    contract_code TEXT NOT NULL,
    batch_code TEXT DEFAULT '',
    item_id INTEGER,
    kg REAL NOT NULL,
    freed_kg REAL NOT NULL DEFAULT 0,
    gap_kg REAL NOT NULL DEFAULT 0,
    target_batch TEXT DEFAULT '',
    target_date TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    operator TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alloc_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT DEFAULT '',
    detail TEXT DEFAULT ''
);
"""

_ITEM_COLUMNS = [
    "id", "submission_id", "batch_code", "contract_code", "buyer", "variety",
    "requested_kg", "allocated_kg", "shortage_kg", "status", "fail_reason",
    "receipt_no", "resend_count", "signed_kg", "shipped_kg", "released_kg",
    "rescheduled_kg", "reschedule_target", "created_at", "updated_at",
]


class AllocationService:
    """配货台账服务：所有公开方法返回可直接 JSON 序列化的 dict。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = Path(db_path) if db_path else Path(store.path)
        self._lock = threading.RLock()
        self._init_schema()
        self.seed_canonical()

    # ------------------------------------------------------------------ 基础设施
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # 轻量迁移：早期版本可能缺少后加的列。
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(alloc_item)")}
            for column, ddl in [("resend_count", "ALTER TABLE alloc_item ADD COLUMN resend_count INTEGER NOT NULL DEFAULT 0")]:
                if column not in existing:
                    conn.execute(ddl)

    def _event(self, conn: sqlite3.Connection, kind: str, ref: str, detail: str) -> None:
        conn.execute(
            "INSERT INTO alloc_event(ts, kind, ref, detail) VALUES (?,?,?,?)",
            (now_ts(), kind, ref, detail),
        )

    def seed_canonical(self, conn: sqlite3.Connection | None = None) -> None:
        """幂等写入 H8 批次与 S1/S2/S3 合同对应关系。"""
        own = conn is None
        cm = self._tx() if own else _NullCtx(conn)
        with cm as db:
            db.execute(
                "INSERT OR IGNORE INTO alloc_batch(code,name,total_kg,harvest_ref,created_at)"
                " VALUES (?,?,?,?,?)",
                (CANONICAL_BATCH["code"], CANONICAL_BATCH["name"],
                 CANONICAL_BATCH["total_kg"], CANONICAL_BATCH["harvest_ref"], now_ts()),
            )
            for c in CANONICAL_CONTRACTS:
                db.execute(
                    "INSERT OR IGNORE INTO alloc_contract(code,buyer,variety,demand_kg,created_at)"
                    " VALUES (?,?,?,?,?)",
                    (c["code"], c["buyer"], c["variety"], c["demand_kg"], now_ts()),
                )

    def reset(self) -> dict[str, Any]:
        """清空配货台账并恢复标准 H8/S1/S2/S3 场景（演示/测试用）。"""
        with self._lock, self._tx() as conn:
            for table in (
                "alloc_event", "alloc_reschedule", "alloc_shipment",
                "alloc_signoff", "alloc_item", "alloc_submission",
                "alloc_contract", "alloc_batch",
            ):
                conn.execute(f"DELETE FROM {table}")
            try:
                conn.execute("DELETE FROM sqlite_sequence")
            except sqlite3.Error:
                pass
            self.seed_canonical(conn)
            self._event(conn, "reset", "H8", "配货台账已重置为标准冲突场景：H8=900kg，S1=500/S2=400/S3=100")
        return self.state()

    # ------------------------------------------------------------------ 视图组装
    @staticmethod
    def _stage(row: sqlite3.Row | dict[str, Any], live: float) -> str:
        status = row["status"]
        if status in ("分配失败", "已释放", "已改约"):
            return status
        signed = round_kg(row["signed_kg"])
        shipped = round_kg(row["shipped_kg"])
        if live <= KG_EPS:
            return status if status in ("已分配",) else "已出库" if shipped > 0 else status
        if shipped > KG_EPS:
            return "部分出库" if shipped + KG_EPS < live else "已出库"
        if signed > KG_EPS:
            return "部分签收" if signed + KG_EPS < live else "已签收"
        return "已分配"

    def _item_view(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        d = {key: row[key] for key in _ITEM_COLUMNS if key in row.keys()}
        allocated = round_kg(d["allocated_kg"])
        signed = round_kg(d["signed_kg"])
        shipped = round_kg(d["shipped_kg"])
        released = round_kg(d["released_kg"])
        rescheduled = round_kg(d["rescheduled_kg"])
        live = round_kg(allocated - released - rescheduled)
        d["requested_kg"] = round_kg(d["requested_kg"])
        d["allocated_kg"] = allocated
        d["shortage_kg"] = round_kg(max(0.0, d["requested_kg"] - allocated))
        d["signed_kg"] = signed
        d["shipped_kg"] = shipped
        d["released_kg"] = released
        d["rescheduled_kg"] = rescheduled
        # 分项回执上的“实际可签重量”就是本次实际分到的重量。
        d["actual_signable_kg"] = allocated
        d["live_kg"] = max(0.0, live)
        # 仍可继续签收的重量（尚未签收、也未退回/改约）。
        d["signable_remaining_kg"] = max(0.0, round_kg(allocated - signed - released - rescheduled))
        # 已有签收凭据、尚未装车的重量（可直接办理出库）。
        d["shippable_kg"] = max(0.0, round_kg(signed - shipped))
        d["stage"] = self._stage(row, max(0.0, live))
        d["signoffs"] = [dict(r) for r in conn.execute(
            "SELECT id,item_id,receipt_no,contract_code,buyer,kg,signer,proof_no,created_at"
            " FROM alloc_signoff WHERE item_id=? ORDER BY id", (d["id"],))]
        d["shipments"] = [dict(r) for r in conn.execute(
            "SELECT id,ship_no,item_id,receipt_no,contract_code,buyer,kg,truck_no,driver,operator,proof_no,created_at"
            " FROM alloc_shipment WHERE item_id=? ORDER BY id", (d["id"],))]
        return d

    def _balance(self, conn: sqlite3.Connection, batch_code: str) -> dict[str, Any] | None:
        batch = conn.execute("SELECT * FROM alloc_batch WHERE code=?", (batch_code,)).fetchone()
        if batch is None:
            return None
        agg = conn.execute(
            """
            SELECT COALESCE(SUM(allocated_kg), 0) AS allocated,
                   COALESCE(SUM(signed_kg), 0) AS signed,
                   COALESCE(SUM(shipped_kg), 0) AS shipped,
                   COALESCE(SUM(released_kg), 0) AS released,
                   COALESCE(SUM(rescheduled_kg), 0) AS rescheduled
            FROM alloc_item WHERE batch_code=?
            """,
            (batch_code,),
        ).fetchone()
        total = round_kg(batch["total_kg"])
        allocated = round_kg(agg["allocated"])
        signed = round_kg(agg["signed"])
        shipped = round_kg(agg["shipped"])
        released = round_kg(agg["released"])
        rescheduled = round_kg(agg["rescheduled"])
        returned = round_kg(released + rescheduled)
        live_reserved = round_kg(allocated - returned)
        available = round_kg(total - live_reserved)
        signed_unshipped = max(0.0, round_kg(signed - shipped))
        unsigned_live = max(0.0, round_kg(allocated - signed - returned))
        # 守恒恒等式：已出库 + 已签收待装车 + 已分配待签收 + 可配余量 == 批次总量
        disposed = round_kg(shipped + signed_unshipped + unsigned_live + max(0.0, available))
        reconciled = abs(disposed - total) < 0.01
        return {
            "code": batch["code"],
            "name": batch["name"],
            "harvest_ref": batch["harvest_ref"],
            "total_kg": total,
            "allocated_gross_kg": allocated,
            "live_reserved_kg": max(0.0, live_reserved),
            "available_kg": max(0.0, available),
            "signed_kg": signed,
            "shipped_kg": shipped,
            "signed_unshipped_kg": signed_unshipped,
            "unsigned_live_kg": unsigned_live,
            "released_kg": released,
            "rescheduled_kg": rescheduled,
            "returned_kg": returned,
            "reconciled": reconciled,
            "waterfall": {
                "已出库": shipped,
                "已签收待装车": signed_unshipped,
                "已分配待签收": unsigned_live,
                "可配余量": max(0.0, available),
            },
        }

    def _free_kg(self, conn: sqlite3.Connection, batch_code: str, total: float) -> float:
        bal = self._balance(conn, batch_code)
        if bal is None:
            return 0.0
        return bal["available_kg"]

    # ------------------------------------------------------------------ 查询
    def state(self) -> dict[str, Any]:
        with self._connect() as conn:
            batches = []
            for b in conn.execute("SELECT * FROM alloc_batch ORDER BY code"):
                bal = self._balance(conn, b["code"])
                items = [self._item_view(conn, r) for r in conn.execute(
                    "SELECT * FROM alloc_item WHERE batch_code=? ORDER BY id", (b["code"],))]
                bal["items"] = items
                batches.append(bal)
            contracts = [self._contract_view(conn, r["code"]) for r in
                         conn.execute("SELECT code FROM alloc_contract ORDER BY code")]
            items = [self._item_view(conn, r) for r in conn.execute(
                "SELECT * FROM alloc_item ORDER BY id")]
            submissions = [dict(r) for r in conn.execute(
                "SELECT * FROM alloc_submission ORDER BY id DESC LIMIT 50")]
            shipments = [dict(r) for r in conn.execute(
                "SELECT * FROM alloc_shipment ORDER BY id DESC LIMIT 100")]
            reschedules = [dict(r) for r in conn.execute(
                "SELECT * FROM alloc_reschedule ORDER BY id DESC LIMIT 100")]
            events = [dict(r) for r in conn.execute(
                "SELECT * FROM alloc_event ORDER BY id DESC LIMIT 80")]
        return {
            "ok": True,
            "batches": batches,
            "contracts": contracts,
            "items": items,
            "submissions": submissions,
            "shipments": shipments,
            "reschedules": reschedules,
            "events": events,
        }

    def list_batches(self) -> dict[str, Any]:
        with self._connect() as conn:
            return {"ok": True, "batches": [
                self._balance(conn, r["code"]) for r in conn.execute("SELECT code FROM alloc_batch ORDER BY code")]}

    def batch_detail(self, batch_code: str) -> dict[str, Any]:
        with self._connect() as conn:
            bal = self._balance(conn, batch_code)
            if bal is None:
                return {"ok": False, "message": f"收获批次 {batch_code} 不存在"}
            bal["items"] = [self._item_view(conn, r) for r in conn.execute(
                "SELECT * FROM alloc_item WHERE batch_code=? ORDER BY id", (batch_code,))]
            bal["shipments"] = [dict(r) for r in conn.execute(
                "SELECT s.* FROM alloc_shipment s JOIN alloc_item i ON i.id=s.item_id "
                "WHERE i.batch_code=? ORDER BY s.id", (batch_code,))]
            return {"ok": True, "batch": bal}

    def list_contracts(self) -> dict[str, Any]:
        with self._connect() as conn:
            return {"ok": True, "contracts": [
                self._contract_view(conn, r["code"]) for r in
                conn.execute("SELECT code FROM alloc_contract ORDER BY code")]}

    def _contract_view(self, conn: sqlite3.Connection, code: str) -> dict[str, Any]:
        c = conn.execute("SELECT * FROM alloc_contract WHERE code=?", (code,)).fetchone()
        if c is None:
            return {"code": code, "exists": False}
        items = [self._item_view(conn, r) for r in conn.execute(
            "SELECT * FROM alloc_item WHERE contract_code=? ORDER BY id", (code,))]
        reschedules = [dict(r) for r in conn.execute(
            "SELECT * FROM alloc_reschedule WHERE contract_code=? ORDER BY id", (code,))]
        demand = round_kg(c["demand_kg"])
        allocated_total = round_kg(sum(i["allocated_kg"] for i in items if i["status"] != "分配失败"))
        signed_total = round_kg(sum(i["signed_kg"] for i in items))
        shipped_total = round_kg(sum(i["shipped_kg"] for i in items))
        signable_now = round_kg(sum(i["signable_remaining_kg"] for i in items))
        shippable_now = round_kg(sum(i["shippable_kg"] for i in items))
        live_total = round_kg(sum(i["live_kg"] for i in items))
        # 缺口：合同申报量与实际分到量之差（S2 场景中为 400-300=100）。
        gap_kg = max(0.0, round_kg(demand - allocated_total))
        outstanding_kg = max(0.0, round_kg(demand - shipped_total))
        batch_codes = sorted({i["batch_code"] for i in items})
        next_steps = self._next_steps(
            code, items, gap_kg, signable_now, shippable_now, batch_codes, conn)
        return {
            "exists": True,
            "code": c["code"],
            "contract_no": c["code"],
            "buyer": c["buyer"],
            "variety": c["variety"],
            "demand_kg": demand,
            "allocated_kg": allocated_total,
            "live_kg": live_total,
            "signed_kg": signed_total,
            "shipped_kg": shipped_total,
            "signable_now_kg": signable_now,
            "shippable_now_kg": shippable_now,
            "gap_kg": gap_kg,
            "outstanding_kg": outstanding_kg,
            "batch_codes": batch_codes,
            "items": items,
            "reschedules": reschedules,
            "next_steps": next_steps,
        }

    def _next_steps(self, code, items, gap_kg, signable_now, shippable_now, batch_codes, conn):
        steps: list[str] = []
        for bc in batch_codes:
            bal = self._balance(conn, bc)
            free = bal["available_kg"] if bal else 0.0
            if shippable_now > KG_EPS:
                steps.append(
                    f"{code} 在 {bc} 已有 {shippable_now:.0f}kg 签收凭据待装车："
                    "可在收获工作台办理「确认出库/装车」，支持同一回执分多车提交。")
            if signable_now > KG_EPS:
                steps.append(
                    f"{code} 在 {bc} 回执尚有 {signable_now:.0f}kg 未签收："
                    "通知收购商按分项回执逐条签收（须使用本合同/本收购商的签收凭据）。")
            if gap_kg > KG_EPS:
                steps.append(
                    f"{code} 尚有配货缺口 {gap_kg:.0f}kg（同批次余量被其他合同先占），"
                    f"当前仍可签收 {signable_now:.0f}kg、待装车 {shippable_now:.0f}kg。"
                    f" {bc} 当前可配余量 {free:.0f}kg，下一步办理："
                    "①查看已分配重量是否被释放退回，退回后可重新分配；"
                    "②对缺口发起「整笔改约」到其他批次/交期（收购商已可接受）；"
                    "③经办人确认后把未签收部分释放回余量池。")
            elif free > KG_EPS and signable_now <= KG_EPS and shippable_now <= KG_EPS:
                steps.append(f"{bc} 当前可配余量 {free:.0f}kg，可用于追加分配或承接退回重量。")
        if not steps:
            steps.append(f"{code} 暂无待办：分配、签收与出库台账一致；如需调整可发起释放或整笔改约。")
        return steps

    def contract_status(self, code: str) -> dict[str, Any]:
        with self._connect() as conn:
            view = self._contract_view(conn, code)
        if not view.get("exists"):
            return {"ok": False, "message": f"合同 {code} 未登记，请先在批量确认中按合同编号报送"}
        view["ok"] = True
        return view

    def receipt_detail(self, receipt_no: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM alloc_item WHERE receipt_no=?", (receipt_no,)).fetchone()
            if row is None:
                return {"ok": False, "message": f"分配签收回执 {receipt_no} 不存在"}
            item = self._item_view(conn, row)
            bal = self._balance(conn, item["batch_code"])
        return {"ok": True, "receipt": item, "batch_balance": bal}

    def list_receipts(self, filters: dict[str, str] | None = None) -> dict[str, Any]:
        filters = filters or {}
        sql = "SELECT * FROM alloc_item WHERE 1=1"
        params: list[Any] = []
        for key, column in [("batch_code", "batch_code"), ("contract_code", "contract_code"),
                            ("buyer", "buyer"), ("status", "status")]:
            value = filters.get(key)
            if value:
                sql += f" AND {column}=?"
                params.append(value)
        sql += " ORDER BY id"
        with self._connect() as conn:
            items = [self._item_view(conn, r) for r in conn.execute(sql, params)]
        return {"ok": True, "items": items, "total": len(items)}

    def submission_detail(self, submission_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            sub = conn.execute("SELECT * FROM alloc_submission WHERE id=?", (submission_id,)).fetchone()
            if sub is None:
                return {"ok": False, "message": f"批量确认单 {submission_id} 不存在"}
            bundle = dict(sub)
            bundle["items"] = [self._item_view(conn, r) for r in conn.execute(
                "SELECT * FROM alloc_item WHERE submission_id=? ORDER BY id", (submission_id,))]
        bundle["ok"] = True
        return bundle

    def loading_check(self, batch_code: str, contract_code: str) -> dict[str, Any]:
        """回答关键核对：同一笔重量此刻仍归该合同先出，还是已退回供重新分配。"""
        with self._connect() as conn:
            bal = self._balance(conn, batch_code)
            if bal is None:
                return {"ok": False, "message": f"收获批次 {batch_code} 不存在"}
            contract = self._contract_view(conn, contract_code)
            items = [i for i in contract.get("items", []) if i["batch_code"] == batch_code]
            if not items:
                return {
                    "ok": True, "batch": bal, "contract_code": contract_code,
                    "ownership": "none",
                    "message": f"合同 {contract_code} 在 {batch_code} 没有分配回执，无对应重量可装车。",
                    "targets": [],
                }
            targets = []
            for item in items:
                if item["status"] == "分配失败":
                    ownership = "failed"
                    verdict = "该分项分配失败，未占用批次余量。"
                elif item["live_kg"] > KG_EPS:
                    ownership = "reserved"
                    verdict = (
                        f"同一 {item['live_kg']:.0f}kg 此刻仍挂在 {contract_code} 的回执 "
                        f"{item['receipt_no']} 名下（未释放、未改约），"
                        f"可为 {contract_code} 先办理装车；其中已有签收凭据待装 "
                        f"{item['shippable_kg']:.0f}kg，未签收 {item['signable_remaining_kg']:.0f}kg。"
                    )
                else:
                    ownership = "returned"
                    verdict = (
                        f"原回执 {item['receipt_no']} 名下重量已全部释放/改约退回 {batch_code} "
                        f"可配余量（退回 {item['released_kg'] + item['rescheduled_kg']:.0f}kg），"
                        f"同一笔重量已可供重新分配，{contract_code} 不能再凭原回执出库。"
                    )
                targets.append({
                    "contract_code": contract_code,
                    "batch_code": batch_code,
                    "receipt_no": item["receipt_no"],
                    "item_id": item["id"],
                    "ownership": ownership,
                    "requested_kg": item["requested_kg"],
                    "allocated_kg": item["allocated_kg"],
                    "live_kg": item["live_kg"],
                    "signed_kg": item["signed_kg"],
                    "shipped_kg": item["shipped_kg"],
                    "signable_remaining_kg": item["signable_remaining_kg"],
                    "shippable_kg": item["shippable_kg"],
                    "released_kg": item["released_kg"],
                    "rescheduled_kg": item["rescheduled_kg"],
                    "stage": item["stage"],
                    "verdict": verdict,
                })
            return {"ok": True, "batch": bal, "contract": {
                "code": contract_code, "buyer": contract.get("buyer"),
                "gap_kg": contract.get("gap_kg"), "next_steps": contract.get("next_steps"),
            }, "targets": targets}

    # ------------------------------------------------------------------ 写入：合同/批次登记
    def upsert_contract(self, payload: dict[str, Any]) -> dict[str, Any]:
        code = str(payload.get("code") or payload.get("contract_code") or "").strip()
        buyer = str(payload.get("buyer") or "").strip()
        if not code or not buyer:
            return {"ok": False, "message": "合同编号与收购商均为必填，且批量确认须保留二者对应关系"}
        demand = parse_kg(payload.get("demand_kg", 0) or 0, "合同数量") if payload.get("demand_kg") not in (None, "") else 0.0
        variety = str(payload.get("variety") or "")
        with self._lock, self._tx() as conn:
            exists = conn.execute("SELECT buyer FROM alloc_contract WHERE code=?", (code,)).fetchone()
            if exists and exists["buyer"] != buyer:
                return {"ok": False, "message": f"合同 {code} 已对应收购商「{exists['buyer']}」，不能改挂「{buyer}」"}
            conn.execute(
                "INSERT INTO alloc_contract(code,buyer,variety,demand_kg,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET buyer=excluded.buyer, variety=excluded.variety, "
                "demand_kg=excluded.demand_kg",
                (code, buyer, variety, demand, now_ts()))
            self._event(conn, "contract_upsert", code, f"登记/核对合同-收购商对应：{code} ↔ {buyer}")
        return {"ok": True, "message": f"合同 {code} 与收购商「{buyer}」对应关系已保留", "contract": self.contract_status(code)}

    def upsert_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        code = str(payload.get("code") or payload.get("batch_code") or "").strip()
        if not code:
            return {"ok": False, "message": "批次编号不能为空"}
        total = parse_kg(payload.get("total_kg", payload.get("total")), "批次总重量")
        name = str(payload.get("name") or f"{code} 收获批次")
        harvest_ref = str(payload.get("harvest_ref") or code)
        with self._lock, self._tx() as conn:
            conn.execute(
                "INSERT INTO alloc_batch(code,name,total_kg,harvest_ref,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET name=excluded.name, total_kg=excluded.total_kg, "
                "harvest_ref=excluded.harvest_ref",
                (code, name, total, harvest_ref, now_ts()))
            self._event(conn, "batch_register", code, f"登记收获批次，可配总重量 {total:.0f}kg")
        return {"ok": True, "message": f"收获批次 {code} 已登记，总重量 {total:.0f}kg", "batch": self.batch_detail(code)}

    # ------------------------------------------------------------------ 核心：批量确认分配
    def confirm_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._confirm_batch(payload)

    def _confirm_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        batch_code = str(payload.get("batch_code") or payload.get("batch") or "").strip()
        raw_items = payload.get("items")
        operator = str(payload.get("operator") or "仓库经办人").strip() or "仓库经办人"
        note = str(payload.get("note") or "").strip()
        if not batch_code:
            return {"ok": False, "message": "缺少收获批次编号 batch_code"}
        if not isinstance(raw_items, list) or not raw_items:
            return {"ok": False, "message": "批量确认至少包含一条合同分配明细 items"}

        client_ref = str(payload.get("client_ref") or "").strip() or (
            f"AUTO-{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}")

        with self._tx() as conn:
            batch = conn.execute("SELECT * FROM alloc_batch WHERE code=?", (batch_code,)).fetchone()
            if batch is None:
                return {"ok": False, "message": f"收获批次 {batch_code} 不存在，请先登记批次"}

            replay = conn.execute(
                "SELECT id FROM alloc_submission WHERE client_ref=?", (client_ref,)).fetchone()
            if replay is not None:
                submission_id = replay["id"]
                replayed = True
            else:
                cur = conn.execute(
                    "INSERT INTO alloc_submission(batch_code,client_ref,operator,note,created_at)"
                    " VALUES (?,?,?,?,?)",
                    (batch_code, client_ref, operator, note, now_ts()))
                submission_id = int(cur.lastrowid)
                replayed = False
                results = self._process_items(conn, submission_id, batch_code, raw_items, operator)
                ok_count = sum(1 for r in results if r["ok"] and r.get("allocated_kg", 0) > KG_EPS)
                partial_count = sum(
                    1 for r in results if r["ok"] and r.get("shortage_kg", 0) > KG_EPS)
                fail_count = sum(1 for r in results if not r["ok"])
                conn.execute(
                    "UPDATE alloc_submission SET item_count=?, ok_count=?, partial_count=?, fail_count=? WHERE id=?",
                    (len(raw_items), ok_count, partial_count, fail_count, submission_id))
                self._event(
                    conn, "batch_confirm", client_ref,
                    f"批次 {batch_code} 批量确认 {len(raw_items)} 条：全额/部分成功 {ok_count}，"
                    f"其中部分分配 {partial_count}，失败/冲突 {fail_count}，经办人 {operator}")

        bundle = self.submission_detail(submission_id)
        # 重新组装本次分项结果（含未落库的重复/校验拒绝项）。
        if replayed:
            bundle["replayed"] = True
            bundle["results"] = [self._result_from_item(i) for i in bundle["items"]]
            bundle["ok"] = True
            bundle["message"] = (
                f"相同幂等键 {client_ref} 的批量确认已受理，原样返回 {len(bundle['items'])} 张分项回执；"
                "未重复占用批次余量。")
        else:
            bundle["results"] = results
            bundle["replayed"] = False
            bundle["ok"] = True
            bundle["message"] = self._batch_message(bundle["results"], batch_code)
        self._sync_harvest_projection(batch_code)
        return bundle

    def _process_items(self, conn, submission_id: int, batch_code: str,
                       raw_items: list[Any], operator: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        ts = now_ts()
        for idx, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                results.append({"ok": False, "index": idx, "message": "明细必须是对象"})
                continue
            contract_code = str(raw.get("contract_code") or raw.get("contract") or raw.get("code") or "").strip()
            try:
                requested = parse_kg(raw.get("requested_kg", raw.get("kg", raw.get("weight"))),
                                     f"合同 {contract_code or idx + 1} 申请重量")
            except AllocationError as exc:
                results.append({"ok": False, "index": idx, "contract_code": contract_code,
                                "code": "BAD_WEIGHT", "message": str(exc)})
                continue

            buyer_override = str(raw.get("buyer") or "").strip()
            contract = conn.execute(
                "SELECT * FROM alloc_contract WHERE code=?", (contract_code,)).fetchone()
            if contract is None:
                if not buyer_override:
                    results.append({
                        "ok": False, "index": idx, "contract_code": contract_code,
                        "code": "CONTRACT_NOT_REGISTERED",
                        "message": f"合同 {contract_code} 未登记且未提供收购商，无法保留合同-收购商对应关系",
                    })
                    continue
                conn.execute(
                    "INSERT INTO alloc_contract(code,buyer,variety,demand_kg,created_at)"
                    " VALUES (?,?,?,?,?)",
                    (contract_code, buyer_override, str(raw.get("variety") or ""), requested, ts))
                buyer = buyer_override
                variety = str(raw.get("variety") or "")
            else:
                buyer = contract["buyer"]
                variety = contract["variety"]
                if buyer_override and buyer_override != buyer:
                    results.append({
                        "ok": False, "index": idx, "contract_code": contract_code,
                        "code": "BUYER_MISMATCH",
                        "message": f"合同 {contract_code} 对应收购商为「{buyer}」，"
                                   f"本次报送「{buyer_override}」不一致，已拒绝以防张冠李戴",
                    })
                    continue

            # 并发/重复防护：同一批次同一合同只允许存在一张未失败的分配分项。
            duplicate = conn.execute(
                "SELECT * FROM alloc_item WHERE batch_code=? AND contract_code=? "
                "AND status != '分配失败' ORDER BY id DESC LIMIT 1",
                (batch_code, contract_code)).fetchone()
            if duplicate is not None:
                dup_view = self._item_view(conn, duplicate)
                results.append({
                    "ok": False, "index": idx, "contract_code": contract_code,
                    "buyer": buyer, "code": "CONTRACT_ALREADY_ALLOCATED",
                    "existing_receipt_no": duplicate["receipt_no"],
                    "existing_item_id": duplicate["id"],
                    "requested_kg": requested,
                    "allocated_kg": 0.0, "actual_signable_kg": 0.0, "shortage_kg": requested,
                    "receipt_no": None,
                    "message": f"合同 {contract_code} 在批次 {batch_code} 已有分配回执 "
                               f"{duplicate['receipt_no']}（{dup_view['stage']}），"
                               "并发或重复提交不得再次消耗批次余量；回执丢失请用重发接口",
                })
                self._event(conn, "confirm_duplicate_blocked", contract_code,
                            f"批次 {batch_code} 重复分配被拦截，已有回执 {duplicate['receipt_no']}")
                continue

            free = self._free_kg(conn, batch_code, 0.0)
            take = round_kg(min(requested, free))
            if take <= KG_EPS:
                cur = conn.execute(
                    "INSERT INTO alloc_item(submission_id,batch_code,contract_code,buyer,variety,"
                    "requested_kg,allocated_kg,shortage_kg,status,fail_reason,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (submission_id, batch_code, contract_code, buyer, variety,
                     requested, 0.0, requested, "分配失败",
                     f"批次 {batch_code} 可配余量不足：申请 {requested:.0f}kg，当前可配 {free:.0f}kg",
                     ts, ts))
                item_id = int(cur.lastrowid)
                row = conn.execute("SELECT * FROM alloc_item WHERE id=?", (item_id,)).fetchone()
                view = self._item_view(conn, row)
                results.append(self._result_from_item(view, ok=False, code="INSUFFICIENT_BALANCE",
                                                      message=view["fail_reason"]))
                self._event(conn, "confirm_failed", contract_code, view["fail_reason"])
                continue

            shortage = round_kg(max(0.0, requested - take))
            status = "已分配"
            cur = conn.execute(
                "INSERT INTO alloc_item(submission_id,batch_code,contract_code,buyer,variety,"
                "requested_kg,allocated_kg,shortage_kg,status,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (submission_id, batch_code, contract_code, buyer, variety,
                 requested, take, shortage, status, ts, ts))
            item_id = int(cur.lastrowid)
            receipt_no = f"RCV-{batch_code}-{contract_code}-{item_id:04d}"
            conn.execute("UPDATE alloc_item SET receipt_no=?, updated_at=? WHERE id=?",
                         (receipt_no, now_ts(), item_id))
            row = conn.execute("SELECT * FROM alloc_item WHERE id=?", (item_id,)).fetchone()
            view = self._item_view(conn, row)
            if shortage > KG_EPS:
                message = (f"实际可签 {take:.0f}kg，缺口 {shortage:.0f}kg"
                           f"（申请 {requested:.0f}kg，批次余量被其他合同先占）")
                code = "PARTIAL_ALLOCATED"
            else:
                message = f"全额分配 {take:.0f}kg，签收回执 {receipt_no} 已签发"
                code = "FULLY_ALLOCATED"
            results.append(self._result_from_item(view, ok=True, code=code, message=message))
            self._event(conn, "receipt_issued", receipt_no,
                        f"批量确认分配：{contract_code} ↔ {buyer}，批次 {batch_code}，"
                        f"申请 {requested:.0f}，实际可签 {take:.0f}，缺口 {shortage:.0f}，经办人 {operator}")
        return results

    @staticmethod
    def _result_from_item(item: dict[str, Any], ok: bool | None = None,
                           code: str = "", message: str = "") -> dict[str, Any]:
        result = {
            "ok": bool(item["status"] != "分配失败") if ok is None else ok,
            "code": code or ("RECEIPT" if item["receipt_no"] else "FAILED"),
            "item_id": item["id"],
            "receipt_no": item["receipt_no"],
            "submission_id": item["submission_id"],
            "batch_code": item["batch_code"],
            "contract_code": item["contract_code"],
            "buyer": item["buyer"],
            "variety": item["variety"],
            "requested_kg": item["requested_kg"],
            "allocated_kg": item["allocated_kg"],
            "actual_signable_kg": item["actual_signable_kg"],
            "shortage_kg": item["shortage_kg"],
            "signed_kg": item["signed_kg"],
            "shipped_kg": item["shipped_kg"],
            "status": item["status"],
            "stage": item["stage"],
            "message": message or item.get("fail_reason", ""),
        }
        return result

    @staticmethod
    def _batch_message(results: list[dict[str, Any]], batch_code: str) -> str:
        ok_items = [r for r in results if r["ok"] and r.get("allocated_kg", 0) > KG_EPS]
        failed = [r for r in results if not r["ok"]]
        parts = [f"批次 {batch_code} 批量确认完成：共 {len(results)} 条，"
                 f"签发/更新分项回执 {len(ok_items)} 张"]
        partial = [r for r in ok_items if r.get("shortage_kg", 0) > KG_EPS]
        if partial:
            parts.append("部分分配：" + "、".join(
                f"{r['contract_code']} 可签 {r['allocated_kg']:.0f}kg/缺 {r['shortage_kg']:.0f}kg"
                for r in partial))
        if failed:
            parts.append("未受理：" + "、".join(
                f"{r.get('contract_code') or '第' + str(r.get('index', '?')) + '行'}（{r.get('message', '')[:24]}）"
                for r in failed))
        return "；".join(parts)

    # ------------------------------------------------------------------ 收购商逐条签收
    def sign_receipt(self, receipt_no: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._sign_receipt(receipt_no, payload)

    def _sign_receipt(self, receipt_no: str, payload: dict[str, Any]) -> dict[str, Any]:
        signer = str(payload.get("signer") or "").strip()
        proof_no = str(payload.get("proof_no") or "").strip()
        buyer_claim = str(payload.get("buyer") or "").strip()
        contract_claim = str(payload.get("contract_code") or "").strip()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM alloc_item WHERE receipt_no=?", (receipt_no,)).fetchone()
            if row is None:
                return {"ok": False, "message": f"分配签收回执 {receipt_no} 不存在"}
            item = self._item_view(conn, row)
            # 合同-收购商对应关系强校验：报送身份必须与回执固化的关系一致。
            if contract_claim and contract_claim != item["contract_code"]:
                return {"ok": False, "message":
                        f"回执 {receipt_no} 属于合同 {item['contract_code']}，不能以合同 {contract_claim} 名义签收"}
            if buyer_claim and buyer_claim != item["buyer"]:
                return {"ok": False, "message":
                        f"回执 {receipt_no} 对应收购商「{item['buyer']}」，"
                        f"签收方「{buyer_claim}」与合同对应关系不符，签收被拒绝"}

            existing_proof = None
            if proof_no:
                existing_proof = conn.execute(
                    "SELECT * FROM alloc_signoff WHERE proof_no=?", (proof_no,)).fetchone()
                if existing_proof is not None:
                    if existing_proof["item_id"] == item["id"]:
                        request_kg = payload.get("kg")
                        compare_kg = (parse_kg(request_kg, "签收重量")
                                      if request_kg not in (None, "") else round_kg(existing_proof["kg"]))
                        if abs(round_kg(existing_proof["kg"]) - compare_kg) < KG_EPS:
                            return {"ok": True, "replayed": True,
                                    "message": f"签收凭据 {proof_no} 已登记，本次为重放，未重复核销",
                                    "signoff": dict(existing_proof), "receipt": item}
                        return {"ok": False, "message":
                                f"签收凭据 {proof_no} 已用于 {receipt_no} 签收 "
                                f"{existing_proof['kg']:.0f}kg，同一凭据不能重复核销"}
                    other = conn.execute(
                        "SELECT i.receipt_no,i.contract_code,i.buyer FROM alloc_item i "
                        "JOIN alloc_signoff s ON s.item_id=i.id WHERE s.proof_no=?",
                        (proof_no,)).fetchone()
                    return {"ok": False, "code": "PROOF_BINDING_MISMATCH",
                            "message": f"签收凭据 {proof_no} 属于合同 {other['contract_code']}"
                                       f"（收购商「{other['buyer']}」、回执 {other['receipt_no']}），"
                                       f"不能拿来替 {item['contract_code']}（收购商「{item['buyer']}」）签收"}

            remaining = item["signable_remaining_kg"]
            if payload.get("kg") in (None, ""):
                kg = remaining
            else:
                kg = parse_kg(payload.get("kg"), "签收重量")
            if kg <= KG_EPS:
                return {"ok": False, "message":
                        f"回执 {receipt_no} 已无可签余量（实际可签 {item['actual_signable_kg']:.0f}kg，"
                        f"已签 {item['signed_kg']:.0f}kg，退回/改约 {item['released_kg'] + item['rescheduled_kg']:.0f}kg）"}
            if round_kg(item["signed_kg"] + kg) > round_kg(
                    item["allocated_kg"] - item["released_kg"] - item["rescheduled_kg"]) + 0.01:
                return {"ok": False, "message":
                        f"签收 {kg:.0f}kg 超过回执剩余可签 {remaining:.0f}kg；"
                        "分项回执返回的实际可签重量与扣减必须一致"}

            if not proof_no:
                seq = conn.execute(
                    "SELECT COUNT(*) c FROM alloc_signoff WHERE item_id=?", (item["id"],)).fetchone()["c"] + 1
                proof_no = f"PRF-{receipt_no}-{seq:02d}"
            ts = now_ts()
            cur = conn.execute(
                "INSERT INTO alloc_signoff(item_id,receipt_no,contract_code,buyer,kg,signer,proof_no,created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (item["id"], receipt_no, item["contract_code"], item["buyer"], kg,
                 signer or item["buyer"], proof_no, ts))
            signoff_id = int(cur.lastrowid)
            conn.execute("UPDATE alloc_item SET signed_kg=signed_kg+?, updated_at=? WHERE id=?",
                         (kg, ts, item["id"]))
            row2 = conn.execute("SELECT * FROM alloc_item WHERE id=?", (item["id"],)).fetchone()
            new_item = self._item_view(conn, row2)
            if new_item["stage"] in ("已签收", "部分签收"):
                conn.execute("UPDATE alloc_item SET status=? WHERE id=?",
                             ("已签收" if new_item["stage"] == "已签收" else "部分签收", item["id"]))
            self._event(conn, "buyer_sign", proof_no,
                        f"收购商「{item['buyer']}」凭 {proof_no} 对 {item['contract_code']} 回执 "
                        f"{receipt_no} 签收 {kg:.0f}kg（累计 {new_item['signed_kg']:.0f}/"
                        f"{new_item['actual_signable_kg']:.0f}kg），签收人 {signer or item['buyer']}")
            signoff = dict(conn.execute("SELECT * FROM alloc_signoff WHERE id=?", (signoff_id,)).fetchone())
        self._sync_harvest_projection(item["batch_code"])
        return {"ok": True, "message":
                f"收购商「{item['buyer']}」已签收 {kg:.0f}kg，凭据 {proof_no}；"
                f"回执累计签收 {new_item['signed_kg']:.0f}kg",
                "signoff": signoff, "receipt": new_item}

    # ------------------------------------------------------------------ 回执重发（丢失补发，不核销）
    def resend_receipt(self, receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with self._lock, self._tx() as conn:
            row = conn.execute("SELECT * FROM alloc_item WHERE receipt_no=?", (receipt_no,)).fetchone()
            if row is None:
                return {"ok": False, "message": f"分配签收回执 {receipt_no} 不存在"}
            conn.execute("UPDATE alloc_item SET resend_count=resend_count+1, updated_at=? WHERE id=?",
                         (now_ts(), row["id"]))
            self._event(conn, "receipt_resend", receipt_no,
                        f"分配签收回执丢失后重发（第 {row['resend_count'] + 1} 次）；"
                        "仅补发凭据副本，不产生新分配、不重复核销")
            item = self._item_view(conn, conn.execute(
                "SELECT * FROM alloc_item WHERE id=?", (row["id"],)).fetchone())
        self._sync_harvest_projection(item["batch_code"])
        return {"ok": True, "reissued": True, "message":
                f"回执 {receipt_no} 已重发（累计 {item['resend_count']} 次）；"
                f"台账保持：可签 {item['actual_signable_kg']:.0f}kg、已签 {item['signed_kg']:.0f}kg、"
                f"已出库 {item['shipped_kg']:.0f}kg，未重复核销",
                "receipt": item}

    def resend_submission(self, submission_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock, self._tx() as conn:
            sub = conn.execute("SELECT * FROM alloc_submission WHERE id=?", (submission_id,)).fetchone()
            if sub is None:
                return {"ok": False, "message": f"批量确认单 {submission_id} 不存在"}
            rows = conn.execute("SELECT id, receipt_no FROM alloc_item WHERE submission_id=?",
                                (submission_id,)).fetchall()
            for r in rows:
                if r["receipt_no"]:
                    conn.execute("UPDATE alloc_item SET resend_count=resend_count+1, updated_at=? WHERE id=?",
                                 (now_ts(), r["id"]))
            self._event(conn, "batch_receipt_resend", str(submission_id),
                        f"批量回执丢失后整批重发，包含 {len(rows)} 个分项；仅补发，不重复核销")
        bundle = self.submission_detail(submission_id)
        bundle["ok"] = True
        bundle["reissued"] = True
        signed_total = round_kg(sum(i["signed_kg"] for i in bundle["items"]))
        bundle["message"] = (
            f"批量回执（确认单 #{submission_id}，幂等键 {sub['client_ref']}）已整批重发；"
            f"各分项签收/出库台账不变，累计已签 {signed_total:.0f}kg，重发不会重复核销。")
        return bundle

    # ------------------------------------------------------------------ 收获工作台：装车出库（可分车）
    def create_shipment(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._create_shipment(payload)

    def _create_shipment(self, payload: dict[str, Any]) -> dict[str, Any]:
        receipt_no = str(payload.get("receipt_no") or "").strip()
        item_id = payload.get("item_id")
        ship_no = str(payload.get("ship_no") or "").strip()
        truck_no = str(payload.get("truck_no") or "").strip()
        driver = str(payload.get("driver") or "").strip()
        operator = str(payload.get("operator") or "收获工作台经办人").strip() or "收获工作台经办人"
        proof_no = str(payload.get("proof_no") or "").strip()

        with self._tx() as conn:
            if receipt_no:
                row = conn.execute("SELECT * FROM alloc_item WHERE receipt_no=?", (receipt_no,)).fetchone()
            elif item_id is not None:
                row = conn.execute("SELECT * FROM alloc_item WHERE id=?", int(item_id)).fetchone()
            else:
                return {"ok": False, "message": "装车出库必须指定 receipt_no 或 item_id"}
            if row is None:
                return {"ok": False, "message": "未找到对应的分配签收回执分项"}
            item = self._item_view(conn, row)

            if ship_no:
                existing_ship = conn.execute(
                    "SELECT * FROM alloc_shipment WHERE ship_no=?", (ship_no,)).fetchone()
                if existing_ship is not None:
                    if existing_ship["item_id"] == item["id"]:
                        return {"ok": True, "replayed": True,
                                "message": f"装车单 {ship_no} 已提交，本次为重放，未重复扣减",
                                "shipment": dict(existing_ship), "receipt": item}
                    return {"ok": False, "message": f"装车单号 {ship_no} 已用于其他回执，不能重复使用"}

            # 出库重量默认取“已签收但尚未装车”的凭据余量。
            if payload.get("kg") in (None, ""):
                kg = item["shippable_kg"]
            else:
                kg = parse_kg(payload.get("kg"), "装车重量")
            if kg <= KG_EPS:
                return {"ok": False,
                        "message": f"回执 {item['receipt_no']} 没有可装车的签收凭据："
                                   "收购商尚未逐条签收，或签收量已全部出库；请先办理签收"}
            if round_kg(item["shipped_kg"] + kg) > round_kg(item["signed_kg"]) + 0.01:
                return {"ok": False, "message":
                        f"装车 {kg:.0f}kg 超出签收凭据覆盖量（已签 {item['signed_kg']:.0f}kg、"
                        f"已装 {item['shipped_kg']:.0f}kg、待装 {item['shippable_kg']:.0f}kg）；"
                        "确认出库必须依据签收凭据扣减对应合同实发"}

            if proof_no:
                proof = conn.execute("SELECT id FROM alloc_signoff WHERE proof_no=? AND item_id=?",
                                     (proof_no, item["id"])).fetchone()
                if proof is None:
                    owner = conn.execute(
                        "SELECT i.contract_code,i.buyer FROM alloc_signoff s JOIN alloc_item i ON i.id=s.item_id "
                        "WHERE s.proof_no=?", (proof_no,)).fetchone()
                    hint = (f"该凭据属于 {owner['contract_code']}（{owner['buyer']}），"
                            if owner else "该签收凭据不存在")
                    return {"ok": False, "code": "PROOF_BINDING_MISMATCH",
                            "message": f"装车凭据 {proof_no} 不属于回执 {item['receipt_no']}（"
                                       f"{item['contract_code']} ↔ {item['buyer']}）；{hint}不能据此出库"}

            if not ship_no:
                seq = conn.execute(
                    "SELECT COUNT(*) c FROM alloc_shipment s JOIN alloc_item i ON i.id=s.item_id "
                    "WHERE i.batch_code=?", (item["batch_code"],)).fetchone()["c"] + 1
                ship_no = f"TRK-{item['batch_code']}-{seq:03d}"
            ts = now_ts()
            cur = conn.execute(
                "INSERT INTO alloc_shipment(ship_no,item_id,receipt_no,contract_code,buyer,kg,"
                "truck_no,driver,operator,proof_no,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ship_no, item["id"], item["receipt_no"], item["contract_code"], item["buyer"], kg,
                 truck_no, driver, operator, proof_no, ts))
            shipment_id = int(cur.lastrowid)
            conn.execute("UPDATE alloc_item SET shipped_kg=shipped_kg+?, updated_at=? WHERE id=?",
                         (kg, ts, item["id"]))
            row2 = conn.execute("SELECT * FROM alloc_item WHERE id=?", (item["id"],)).fetchone()
            new_item = self._item_view(conn, row2)
            conn.execute("UPDATE alloc_item SET status=? WHERE id=?",
                         (new_item["stage"], item["id"]))
            self._event(conn, "shipment_out", ship_no,
                        f"收获工作台确认装车出库：{item['contract_code']} ↔ {item['buyer']}，"
                        f"回执 {item['receipt_no']}，本车 {kg:.0f}kg（车牌 {truck_no or '未填'}、"
                        f"司机 {driver or '未填'}），累计出库 {new_item['shipped_kg']:.0f}/"
                        f"{new_item['actual_signable_kg']:.0f}kg，经办人 {operator}")
            shipment = dict(conn.execute("SELECT * FROM alloc_shipment WHERE id=?", (shipment_id,)).fetchone())
            bal = self._balance(conn, item["batch_code"])
        self._sync_harvest_projection(item["batch_code"])
        return {"ok": True, "message":
                f"装车单 {ship_no} 已确认出库 {kg:.0f}kg（{item['contract_code']} / {item['buyer']}）；"
                f"本回执累计实发 {new_item['shipped_kg']:.0f}kg，批次台账已按签收凭据扣减",
                "shipment": shipment, "receipt": new_item, "batch_balance": bal}

    # ------------------------------------------------------------------ 释放 / 改约
    def release_item(self, item_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        reason = str(payload.get("reason") or "经办人释放未签收余量").strip()
        operator = str(payload.get("operator") or "仓库经办人").strip()
        with self._lock, self._tx() as conn:
            row = conn.execute("SELECT * FROM alloc_item WHERE id=?", (int(item_id),)).fetchone()
            if row is None:
                return {"ok": False, "message": f"分配分项 {item_id} 不存在"}
            item = self._item_view(conn, row)
            releasable = item["signable_remaining_kg"]  # 仅未签收部分可退回
            if payload.get("kg") in (None, ""):
                kg = releasable
            else:
                kg = parse_kg(payload.get("kg"), "释放重量")
            if kg <= KG_EPS or releasable <= KG_EPS:
                return {"ok": False, "message":
                        f"回执 {item['receipt_no']} 没有可释放的未签收重量（已签 {item['signed_kg']:.0f}kg、"
                        f"已出库 {item['shipped_kg']:.0f}kg）；已实际签收/出库的量不能并回可售余量"}
            if kg > releasable + 0.01:
                return {"ok": False, "message":
                        f"释放 {kg:.0f}kg 超过可释放的未签收余量 {releasable:.0f}kg；"
                        "已被收购商签收或已出库的重量不得退回"}
            ts = now_ts()
            conn.execute("UPDATE alloc_item SET released_kg=released_kg+?, updated_at=? WHERE id=?",
                         (kg, ts, item["id"]))
            new_item = self._item_view(conn, conn.execute(
                "SELECT * FROM alloc_item WHERE id=?", (item["id"],)).fetchone())
            final_status = "已释放" if new_item["live_kg"] <= KG_EPS else new_item["stage"]
            conn.execute("UPDATE alloc_item SET status=? WHERE id=?", (final_status, item["id"]))
            self._event(conn, "release", item["receipt_no"],
                        f"释放 {kg:.0f}kg 回批次 {item['batch_code']} 可配余量，合同 {item['contract_code']}，"
                        f"原因：{reason}，经办人 {operator}；已签收/已出库部分不动")
            new_item = self._item_view(conn, conn.execute(
                "SELECT * FROM alloc_item WHERE id=?", (item["id"],)).fetchone())
            bal = self._balance(conn, item["batch_code"])
        self._sync_harvest_projection(item["batch_code"])
        return {"ok": True, "message": f"已释放 {kg:.0f}kg 回 {item['batch_code']} 可配余量，可供重新分配",
                "receipt": new_item, "batch_balance": bal}

    def reschedule_contract(self, code: str, payload: dict[str, Any]) -> dict[str, Any]:
        target_batch = str(payload.get("target_batch") or "").strip()
        target_date = str(payload.get("target_date") or "").strip()
        reason = str(payload.get("reason") or "收购商接受整笔改约").strip()
        operator = str(payload.get("operator") or "经办人").strip()
        batch_code = str(payload.get("batch_code") or "").strip()
        with self._lock, self._tx() as conn:
            contract = conn.execute("SELECT * FROM alloc_contract WHERE code=?", (code,)).fetchone()
            if contract is None:
                return {"ok": False, "message": f"合同 {code} 未登记"}
            item_row = None
            if batch_code:
                item_row = conn.execute(
                    "SELECT * FROM alloc_item WHERE contract_code=? AND batch_code=? "
                    "AND status != '分配失败' ORDER BY id DESC LIMIT 1", (code, batch_code)).fetchone()
            else:
                item_row = conn.execute(
                    "SELECT * FROM alloc_item WHERE contract_code=? AND status != '分配失败' "
                    "ORDER BY id DESC LIMIT 1", (code,)).fetchone()
            item = self._item_view(conn, item_row) if item_row is not None else None
            if payload.get("kg") in (None, ""):
                # 整笔改约默认处理合同尚未出库的全部数量（已出库部分不在改约范围内）。
                shipped_total = conn.execute(
                    "SELECT COALESCE(SUM(shipped_kg),0) s FROM alloc_item WHERE contract_code=?",
                    (code,)).fetchone()["s"]
                base_demand = round_kg(contract["demand_kg"] or (item["requested_kg"] if item else 0))
                kg = round_kg(max(0.0, base_demand - round_kg(shipped_total)))
                if kg <= KG_EPS and item is not None:
                    kg = item["live_kg"]
            else:
                kg = parse_kg(payload.get("kg"), "改约重量")
            if kg <= KG_EPS:
                return {"ok": False, "message": "改约重量必须大于 0（合同可能已全部出库，无需改约）"}

            # 可从当前批次腾出的只有“未签收”的在配重量；已签收/已出库不回池。
            releasable = item["signable_remaining_kg"] if item else 0.0
            freed = round_kg(min(kg, releasable))
            gap = round_kg(max(0.0, kg - freed))
            ref_no = f"RSH-{code}-{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
            ts = now_ts()
            cur = conn.execute(
                "INSERT INTO alloc_reschedule(ref_no,contract_code,batch_code,item_id,kg,freed_kg,gap_kg,"
                "target_batch,target_date,reason,operator,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (ref_no, code, item["batch_code"] if item else batch_code, item["id"] if item else None,
                 kg, freed, gap, target_batch, target_date, reason, operator, ts))
            reschedule_id = int(cur.lastrowid)
            if freed > KG_EPS and item is not None:
                remaining_live = round_kg(item["live_kg"] - freed)
                new_status = "已改约" if remaining_live <= KG_EPS else item["status"]
                target_note = f"改约至 {target_batch or '待定批次'} {target_date or '交期待定'}：{reason}"
                conn.execute(
                    "UPDATE alloc_item SET rescheduled_kg=rescheduled_kg+?, status=?, "
                    "reschedule_target=?, updated_at=? WHERE id=?",
                    (freed, new_status, target_note, ts, item["id"]))
            self._event(conn, "reschedule", ref_no,
                        f"合同 {code}（收购商「{contract['buyer']}」）整笔改约 {kg:.0f}kg："
                        f"其中从 {item['batch_code'] if item else batch_code or '-'} 未签收部分腾出 {freed:.0f}kg 回余量池，"
                        f"缺口/已履约外 {gap:.0f}kg 改到 {target_batch or '其他批次'}（{target_date or '交期待定'}）；"
                        f"原因：{reason}，经办人 {operator}")
            record = dict(conn.execute("SELECT * FROM alloc_reschedule WHERE id=?", (reschedule_id,)).fetchone())
            contract_view = self._contract_view(conn, code)
            bal = self._balance(conn, item["batch_code"]) if item else None
        return {"ok": True, "message":
                f"合同 {code} 整笔改约已登记（{ref_no}）：{freed:.0f}kg 未签收配货退回 "
                f"{item['batch_code'] if item else ''} 余量池，{gap:.0f}kg 缺口转 {target_batch or '后续批次'}"
                f"（{target_date or '交期待定'}）；已签收/已出库量保持扣减不变",
                "reschedule": record, "contract": contract_view, "batch_balance": bal}

    # ------------------------------------------------------------------ 标准场景一键载入
    def load_demo_scenario(self) -> dict[str, Any]:
        """按题目叙事确定性地造出关键局面：

        1. S3 先报送并占到 H8 的 100kg；
        2. 仓库再批量确认 S1=500、S2=400：S1 全额 500，S2 仅可签 300、缺口 100；
        3. S2 原 400 提交尚未出库，S3 已获 100。
        幂等：场景已存在时直接返回当前局面，不重复造数据。
        """
        with self._lock:
            self.seed_canonical()
            with self._connect() as conn:
                done = conn.execute(
                    "SELECT COUNT(*) c FROM alloc_submission WHERE client_ref IN (?,?)",
                    ("DEMO-H8-S3-100", "DEMO-H8-S1S2-900")).fetchone()["c"]
            if done < 2:
                self.confirm_batch({
                    "batch_code": "H8", "client_ref": "DEMO-H8-S3-100",
                    "operator": "场景脚本", "note": "S3 同时报送 100kg，先占到批次余量",
                    "items": [{"contract_code": "S3", "requested_kg": 100}],
                })
                self.confirm_batch({
                    "batch_code": "H8", "client_ref": "DEMO-H8-S1S2-900",
                    "operator": "仓库经办人", "note": "仓库准备分给 S1 500、S2 400",
                    "items": [
                        {"contract_code": "S1", "requested_kg": 500},
                        {"contract_code": "S2", "requested_kg": 400},
                    ],
                })
            check = self.loading_check("H8", "S2")
            return {"ok": True, "loaded": True, "message":
                    "H8 冲突场景已就绪：S3 已占 100kg；S1 分到 500kg；S2 原报 400kg 实际可签 300kg、缺口 100kg，尚未出库。",
                    "loading_check": check, "state": self.state()}

    # ------------------------------------------------------------------ 同步到通用收获台账投影
    def _sync_harvest_projection(self, batch_code: str) -> None:
        """把配货台账摘要回写到通用 harvest 模块的 H8 记录，供收获列表/工作台联动。

        投影是派生数据，失败不影响配货主事务。
        """
        try:
            bal = self.batch_detail(batch_code)
            if not bal.get("ok"):
                return
            batch = bal["batch"]
            from app.store import store
            with store.edit("harvest"):
                rows = store.rows("harvest")
                target = next(
                    (r for r in rows if str(r.get("批次编号", "")) == batch_code
                     or str(r.get("id", "")) == str(batch_code)),
                    None,
                )
                if target is None:
                    return
                target["配货状态"] = "跨合同配货中"
                target["批次总重量kg"] = batch["total_kg"]
                target["已分配预留kg"] = batch["live_reserved_kg"]
                target["已签收kg"] = batch["signed_kg"]
                target["已出库kg"] = batch["shipped_kg"]
                target["可配余量kg"] = batch["available_kg"]
                target["配货台账"] = [
                    {
                        "回执号": i["receipt_no"], "合同编号": i["contract_code"],
                        "收购商": i["buyer"], "申请kg": i["requested_kg"],
                        "实际可签kg": i["actual_signable_kg"], "已签kg": i["signed_kg"],
                        "已出库kg": i["shipped_kg"], "待装车kg": i["shippable_kg"],
                        "状态": i["stage"],
                    }
                    for i in batch["items"] if i["receipt_no"]
                ]
        except Exception:
            # 投影同步永远不能破坏配货主流程。
            pass


class _NullCtx:
    """seed_canonical 复用外部连接时的空上下文。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, *exc: Any) -> bool:
        return False


allocation_service = AllocationService()
