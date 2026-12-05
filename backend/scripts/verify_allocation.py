#!/usr/bin/env python3
"""H8/S1/S2/S3 跨合同配货全链路场景核验脚本（真实 HTTP + 线程并发）。

用法（在 backend 目录下）：

    .venv/bin/python scripts/verify_allocation.py
    .venv/bin/python scripts/verify_allocation.py --port 8021 --keep-db

脚本会在临时目录启动一个 uvicorn 子进程（WORKBENCH_DB 指向临时 sqlite），
按题目叙事逐步调用 /api/allocation/* 接口并断言全部关键不变量，
最后用多线程并发提交验证“一个合同不会消耗两次批次余量、总量不超过 900kg”。
任何断言失败都会以非零退出码结束并打印失败环节。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent


class VerifyFailure(AssertionError):
    pass


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None,
             expect_ok: bool = True) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
            if expect_ok:
                raise VerifyFailure(f"{method} {path} 返回 HTTP {exc.code}: {payload}")
        if expect_ok and payload.get("ok") is False:
            raise VerifyFailure(f"{method} {path} 业务失败: {payload.get('message')}")
        return payload

    def get(self, path: str) -> dict:
        return self.call("GET", path)

    def post(self, path: str, body: dict | None = None) -> dict:
        return self.call("POST", path, body or {})

    def post_expect_false(self, path: str, body: dict) -> dict:
        return self.call("POST", path, body, expect_ok=False)


def wait_health(client: Client, deadline: float = 40.0) -> None:
    start = time.time()
    last = None
    while time.time() - start < deadline:
        try:
            health = client.get("/api/health")
            if health.get("ok"):
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.4)
    raise VerifyFailure(f"后端健康检查超时：{last}")


def state(client: Client) -> dict:
    return client.get("/api/allocation/state")


def batch_balance(client: Client, code: str = "H8") -> dict:
    data = state(client)
    return next(b for b in data["batches"] if b["code"] == code)


def item(client: Client, contract: str, code: str = "H8") -> dict:
    data = state(client)
    rows = [i for i in data["items"] if i["contract_code"] == contract and i["batch_code"] == code]
    assert rows, f"缺少合同 {contract} 的配货分项"
    return rows[-1]


def check(cond: bool, label: str, detail: object = None) -> None:
    if not cond:
        raise VerifyFailure(f"断言失败：{label}；detail={detail}")
    print(f"  ✅ {label}")


def run_narrative(client: Client) -> None:
    print("\n[阶段1] 重置并复现 H8=900 / S1=500 / S2=400 / S3=100 冲突")
    client.post("/api/allocation/admin/reset")
    bal = batch_balance(client)
    check(bal["total_kg"] == 900 and bal["available_kg"] == 900, "初始 H8 可配余量 900kg", bal)

    s3 = client.post("/api/allocation/batch-confirm", {
        "batch_code": "H8", "client_ref": "VERIFY-S3-100", "operator": "脚本",
        "items": [{"contract_code": "S3", "requested_kg": 100}],
    })
    check(s3["results"][0]["allocated_kg"] == 100, "S3 同时报送 100kg 先占到批次余量")

    batch = client.post("/api/allocation/batch-confirm", {
        "batch_code": "H8", "client_ref": "VERIFY-S1-S2-900", "operator": "仓库经办人",
        "items": [
            {"contract_code": "S1", "requested_kg": 500},
            {"contract_code": "S2", "requested_kg": 400},
        ],
    })
    by = {r["contract_code"]: r for r in batch["results"]}
    check(by["S1"]["actual_signable_kg"] == 500, "S1 分项回执实际可签 500kg")
    check(by["S2"]["actual_signable_kg"] == 300 and by["S2"]["shortage_kg"] == 100,
          "S2 原报 400kg，实际可签 300kg、缺口 100kg", by["S2"])
    bal = batch_balance(client)
    check(bal["available_kg"] == 0 and bal["live_reserved_kg"] == 900,
          "H8 900kg 全部分配到位、可配余量 0")
    check(bal["reconciled"], "批次重量恒等式对账一致", bal["waterfall"])

    s1 = item(client, "S1")
    s2 = item(client, "S2")
    check(s1["buyer"] == "厦门水产集团" and s2["buyer"] == "福州远洋渔业"
          and item(client, "S3")["buyer"] == "上海水产批发",
          "批量确认保留合同↔收购商对应关系")

    print("\n[阶段2] S1 已签收 500kg，批量回执丢失后重发不得重复核销")
    sign1 = client.post(f"/api/allocation/receipts/{s1['receipt_no']}/sign", {
        "kg": 500, "proof_no": "PROOF-VERIFY-S1-500", "buyer": "厦门水产集团",
    })
    check(sign1["ok"], "S1 收购商逐条签收 500kg")
    client.post(f"/api/allocation/submissions/{s1['submission_id']}/resend", {})
    resent = client.post(f"/api/allocation/receipts/{s1['receipt_no']}/resend", {})
    check(resent["receipt"]["signed_kg"] == 500 and resent["receipt"]["resend_count"] >= 1,
          "单张回执重发后台账签收量仍为 500kg")
    replay = client.post("/api/allocation/batch-confirm", {
        "batch_code": "H8", "client_ref": "VERIFY-S1-S2-900",
        "items": [{"contract_code": "S1", "requested_kg": 500},
                  {"contract_code": "S2", "requested_kg": 400}],
    })
    check(replay.get("replayed") is True, "相同 client_ref 重试幂等返回原批量回执")
    s1 = item(client, "S1")
    check(s1["signed_kg"] == 500 and len(s1["signoffs"]) == 1,
          "重发/重放后 S1 只有一条签收核销记录，未重复核销")

    print("\n[阶段3] S2 未签数量可继续；S2 签收证明不能替 S1 签 400kg")
    c2 = client.get("/api/allocation/contracts/S2")
    check(c2["signable_now_kg"] == 300 and c2["gap_kg"] == 100,
          "合同视图显示 S2 仍可签 300kg、缺口 100kg",
          {"signable": c2["signable_now_kg"], "gap": c2["gap_kg"]})
    check(any("缺口 100kg" in s for s in c2["next_steps"]), "给出缺口下一步办理路径", c2["next_steps"])
    sign2 = client.post(f"/api/allocation/receipts/{s2['receipt_no']}/sign", {
        "kg": 300, "proof_no": "PROOF-VERIFY-S2-300", "buyer": "福州远洋渔业",
    })
    check(sign2["ok"], "S2 收购商签收眼前可发的 300kg")
    attack = client.post_expect_false(f"/api/allocation/receipts/{s1['receipt_no']}/sign", {
        "kg": 400, "proof_no": "PROOF-VERIFY-S2-300", "buyer": "厦门水产集团",
    })
    check(attack.get("code") == "PROOF_BINDING_MISMATCH",
          "S2 的签收凭据被用于 S1 时被绑定校验拒绝", attack.get("message"))
    s1 = item(client, "S1")
    s2 = item(client, "S2")
    check(s1["signed_kg"] == 500 and len(s1["signoffs"]) == 1, "攻击未给 S1 增加任何核销")
    check(s2["signed_kg"] == 300, "S2 签收量保持 300kg")

    print("\n[阶段4] 收获工作台核对同一 300kg 并分车装车")
    lc = client.get("/api/allocation/loading-check?batch_code=H8&contract_code=S2")
    t2 = next(t for t in lc["targets"] if t["receipt_no"] == s2["receipt_no"])
    check(t2["ownership"] == "reserved" and t2["live_kg"] == 300,
          "装车前核对：同一 300kg 仍归属 S2 回执，可为 S2 先出", t2["verdict"])
    ship_a = client.post("/api/allocation/shipments", {
        "receipt_no": s2["receipt_no"], "kg": 180, "truck_no": "闽F-VERIFY-01",
        "driver": "甲", "proof_no": "PROOF-VERIFY-S2-300",
    })
    check(ship_a["ok"], "S2 第一车装车 180kg（分车）")
    ship_b = client.post("/api/allocation/shipments", {
        "receipt_no": s2["receipt_no"], "kg": 120, "truck_no": "闽F-VERIFY-02", "driver": "乙",
    })
    check(ship_b["ok"], "S2 第二车装车 120kg（分车）")
    s2 = item(client, "S2")
    check(s2["shipped_kg"] == 300 and s2["stage"] == "已出库" and len(s2["shipments"]) == 2,
          "S2 300kg 分两车全部出库，实发扣减 300")
    bal = batch_balance(client)
    check(bal["shipped_kg"] == 300 and bal["reconciled"],
          "批次台账实际扣减与查询一致（已出库 300，恒等式平衡）", bal["waterfall"])
    over = client.post_expect_false("/api/allocation/shipments",
                                    {"receipt_no": s2["receipt_no"], "kg": 1})
    check(not over["ok"], "无签收凭据余量时不能再装车")

    print("\n[阶段5] S2 缺口 100kg 整笔改约到 H9；已出库 300 不回并")
    rs = client.post("/api/allocation/contracts/S2/reschedule", {
        "kg": 100, "target_batch": "H9", "target_date": "2026-12-18",
        "reason": "S3 先占 100kg 导致 S2 差 100kg，收购商接受整笔改约",
    })
    check(rs["ok"] and rs["reschedule"]["gap_kg"] == 100
          and rs["reschedule"]["freed_kg"] == 0,
          "100kg 缺口登记改约，已出库的 300kg 不退回余量池", rs["reschedule"])
    bal = batch_balance(client)
    check(bal["available_kg"] == 0 and bal["shipped_kg"] == 300, "改约后 H8 余额不变")

    print("\n[阶段6] 另一条路径：300kg 被退回后可供重新分配")
    client.post("/api/allocation/admin/reset")
    client.post("/api/allocation/scenario/load")
    s2 = item(client, "S2")
    lc_before = client.get("/api/allocation/loading-check?batch_code=H8&contract_code=S2")
    tb = next(t for t in lc_before["targets"] if t["receipt_no"] == s2["receipt_no"])
    check(tb["ownership"] == "reserved", "重置场景下 S2 的 300kg 初始仍为预留")
    rel = client.post(f"/api/allocation/items/{s2['id']}/release",
                       {"kg": 300, "reason": "整笔改约，300kg 退回重新分配"})
    check(rel["ok"], "释放 S2 未签收的 300kg")
    lc_after = client.get("/api/allocation/loading-check?batch_code=H8&contract_code=S2")
    ta = next(t for t in lc_after["targets"] if t["receipt_no"] == s2["receipt_no"])
    check(ta["ownership"] == "returned" and lc_after["batch"]["available_kg"] == 300,
          "核对结论变为：同一 300kg 已退回 H8 可配余量，可供重新分配", ta["verdict"])
    client.post("/api/allocation/contracts",
                 {"code": "S4", "buyer": "宁德新收购商", "variety": "大黄鱼", "demand_kg": 300})
    r4 = client.post("/api/allocation/batch-confirm", {
        "batch_code": "H8", "client_ref": "VERIFY-S4-REALLOC",
        "items": [{"contract_code": "S4", "requested_kg": 300}],
    })
    check(r4["results"][0]["allocated_kg"] == 300, "退回的 300kg 重新分配给 S4 成功")
    old_ship = client.post_expect_false("/api/allocation/shipments",
                                        {"receipt_no": s2["receipt_no"], "kg": 1})
    check(not old_ship["ok"], "S2 原回执已无 live 重量，不能再凭旧回执出库")

    print("\n[阶段7] 批量中后来失败的合同不能把已出库量并回可售余量")
    client.post("/api/allocation/admin/reset")
    client.post("/api/allocation/batch-confirm", {
        "batch_code": "H8", "client_ref": "VERIFY-FULL",
        "items": [{"contract_code": "S1", "requested_kg": 500},
                  {"contract_code": "S2", "requested_kg": 400}],
    })
    s1 = item(client, "S1")
    client.post(f"/api/allocation/receipts/{s1['receipt_no']}/sign",
                {"kg": 500, "proof_no": "PROOF-VERIFY-S1-SHIP", "buyer": "厦门水产集团"})
    client.post("/api/allocation/shipments",
                {"receipt_no": s1["receipt_no"], "kg": 500, "truck_no": "闽F-VERIFY-S1"})
    late = client.post_expect_false("/api/allocation/batch-confirm", {
        "batch_code": "H8", "client_ref": "VERIFY-LATE-S3",
        "items": [{"contract_code": "S3", "requested_kg": 100}],
    })
    check(late["results"][0]["code"] == "INSUFFICIENT_BALANCE", "随后 S3 的 100kg 确认失败")
    bal = batch_balance(client)
    check(bal["shipped_kg"] == 500 and bal["available_kg"] == 0 and bal["reconciled"],
          "S1 已出库 500kg 仍保持扣减，没有被失败批量并回可售余量", bal)
    release_s1 = client.post_expect_false(f"/api/allocation/items/{s1['id']}/release", {"kg": 500})
    check(not release_s1["ok"], "已签收并出库的 S1 分项禁止释放回池")


def run_concurrency(client: Client) -> None:
    print("\n[阶段8] HTTP 多线程并发提交（真实 uvicorn + sqlite 事务）")
    client.post("/api/allocation/admin/reset")

    # 8.1 16 个线程同时提交同一份 [S1 500, S2 400]，各自不同幂等键
    def dup_batch(i: int) -> dict:
        return client.post("/api/allocation/batch-confirm", {
            "batch_code": "H8", "client_ref": f"VERIFY-CONC-DUP-{i}",
            "items": [{"contract_code": "S1", "requested_kg": 500},
                      {"contract_code": "S2", "requested_kg": 400}],
        })

    with ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = list(pool.map(dup_batch, range(16)))
    accepted = [o for o in outcomes if o.get("ok")]
    check(len(accepted) == 16, "16 个并发请求均被受理（分项级防重，不产生 500）")
    data = state(client)
    s1_receipts = [i for i in data["items"] if i["contract_code"] == "S1" and i["receipt_no"]]
    s2_receipts = [i for i in data["items"] if i["contract_code"] == "S2" and i["receipt_no"]]
    check(len(s1_receipts) == 1 and sum(i["allocated_kg"] for i in s1_receipts) == 500,
          "并发后 S1 只有一张 500kg 回执，未消耗两次余量")
    check(len(s2_receipts) == 1 and sum(i["allocated_kg"] for i in s2_receipts) == 400,
          "并发后 S2 只有一张 400kg 回执，未消耗两次余量")
    bal = batch_balance(client)
    check(bal["available_kg"] == 0 and bal["reconciled"], "并发后 H8 余量 0 且对账一致")

    # 8.2 S1/S2/S3 各 4 个线程抢 900kg（需求合计 1000），不得超卖
    client.post("/api/allocation/admin/reset")
    tasks = [("S1", 500)] * 4 + [("S2", 400)] * 4 + [("S3", 100)] * 4

    def race(task: tuple[str, int], idx: int) -> dict:
        code, kg = task
        return client.post("/api/allocation/batch-confirm", {
            "batch_code": "H8", "client_ref": f"VERIFY-CONC-RACE-{code}-{idx}",
            "items": [{"contract_code": code, "requested_kg": kg}],
        })

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda pair: race(pair[0], pair[1]),
                      [(t, i) for i, t in enumerate(tasks)]))
    data = state(client)
    bal = next(b for b in data["batches"] if b["code"] == "H8")
    totals = {"S1": 0.0, "S2": 0.0, "S3": 0.0}
    for i in data["items"]:
        if i["status"] != "分配失败":
            totals[i["contract_code"]] += i["allocated_kg"]
    check(sum(totals.values()) <= 900.01 and bal["available_kg"] == 0,
          f"三合同并发争抢后总分配 {sum(totals.values()):.0f}kg ≤ 900，无超卖", totals)
    check(totals["S1"] <= 500.01 and totals["S2"] <= 400.01 and totals["S3"] <= 100.01,
          "每个合同累计分配不超过其申报量", totals)
    check(bal["reconciled"], "并发结束后重量恒等式仍然成立", bal["waterfall"])


def main() -> int:
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8021
    keep_db = "--keep-db" in sys.argv
    tmp_dir = Path(tempfile.mkdtemp(prefix="alloc-verify-"))
    db_path = tmp_dir / "workbench.sqlite3"
    env = dict(os.environ)
    env["WORKBENCH_DB"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_DIR)

    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(BACKEND_DIR), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    client = Client(f"http://127.0.0.1:{port}")
    try:
        wait_health(client)
        print(f"后端已启动：http://127.0.0.1:{port}（DB={db_path}）")
        run_narrative(client)
        run_concurrency(client)
        print("\n🎉 全部场景断言通过：跨合同配货、回执签收绑定、分车出库、重发幂等、"
              "退回重配、改约与并发安全均符合预期。")
        return 0
    except VerifyFailure as exc:
        print(f"\n❌ 核验失败：{exc}", file=sys.stderr)
        try:
            server.terminate()
            out = server.stdout.read(2000) if server.stdout else ""
            print(out, file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return 1
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        if keep_db:
            print(f"临时数据库保留在：{tmp_dir}")
        else:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
