"""跨合同配货场景测试：H8=900kg，S1=500/S2=400/S3=100 冲突全链路。

覆盖题目要求的全部不变量：
- 批量按合同编号确认，分项回执返回实际可签重量，查询与扣减一致；
- 并发/重复提交不能让一个合同消耗两次批次余量；
- 合同↔收购商对应关系固化，S2 的签收证明不能替 S1 签收；
- S1 已签收 500kg 后回执重发/幂等重放不重复核销，S2 未签部分可继续；
- 分车装车凭签收凭据扣减实发；同一 300kg 可核对为“S2 先出”或“已退回重配”；
- 整笔改约与释放只动未签收重量，已出库量不会并回可售余量；
- S3 先占 100kg 后 S2 缺口 100kg，合同视图给出可签量与下一步办理路径。

本模块在导入 app 之前把 WORKBENCH_DB 指向进程内唯一临时库，
保证与 tests/test_api.py 同进程运行时互不污染（每个 pytest 进程一份新库）。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_TMP_DB_DIR = tempfile.mkdtemp(prefix="alloc-pytest-")
os.environ["WORKBENCH_DB"] = str(Path(_TMP_DB_DIR) / "workbench.sqlite3")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.allocation import AllocationService, allocation_service  # noqa: E402

client = TestClient(app)
DB_PATH = os.environ["WORKBENCH_DB"]


def call(method: str, path: str, body: dict | None = None) -> dict:
    resp = client.request(method, path, json=body if body is not None else None)
    assert resp.status_code == 200, (path, resp.status_code, resp.text)
    return resp.json()


def reset_ledger() -> dict:
    return call("POST", "/api/allocation/admin/reset")


def batch_confirm(items: list[dict], ref: str, batch: str = "H8") -> dict:
    return call("POST", "/api/allocation/batch-confirm", {
        "batch_code": batch, "client_ref": ref, "operator": "测试仓管", "items": items,
    })


def find_item(state: dict, contract: str, batch: str = "H8") -> dict:
    matches = [i for i in state["items"] if i["contract_code"] == contract and i["batch_code"] == batch]
    assert matches, f"未找到 {contract} 在 {batch} 的分项"
    return matches[-1]


def balance(state: dict, batch: str = "H8") -> dict:
    return next(b for b in state["batches"] if b["code"] == batch)


class AllocationScenarioTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_ledger()

    # ---------------------------------------------------------- 路由与快照
    def test_01_allocation_routes_registered_before_dynamic_resource(self) -> None:
        data = call("GET", "/api/allocation/state")
        self.assertTrue(data["ok"])
        self.assertEqual({b["code"] for b in data["batches"]}, {"H8"})
        check = call("GET", "/api/allocation/loading-check?batch_code=H8&contract_code=S2")
        self.assertTrue(check["ok"])
        health = client.get("/api/health").json()
        self.assertEqual(health["modules"], 20)

    # ---------------------------------------------------------- 标准冲突局面
    def test_02_demo_scenario_reaches_canonical_state(self) -> None:
        data = call("POST", "/api/allocation/scenario/load")
        self.assertTrue(data["ok"], data)
        state = data["state"]
        bal = balance(state)
        self.assertEqual(bal["total_kg"], 900)
        self.assertEqual(bal["available_kg"], 0)
        self.assertEqual(bal["live_reserved_kg"], 900)
        self.assertTrue(bal["reconciled"], bal)
        s1 = find_item(state, "S1")
        s2 = find_item(state, "S2")
        s3 = find_item(state, "S3")
        self.assertEqual(s1["buyer"], "厦门水产集团")
        self.assertEqual(s1["allocated_kg"], 500)
        self.assertEqual(s1["actual_signable_kg"], 500)
        self.assertEqual(s2["buyer"], "福州远洋渔业")
        self.assertEqual(s2["requested_kg"], 400)
        self.assertEqual(s2["allocated_kg"], 300)
        self.assertEqual(s2["shortage_kg"], 100)
        self.assertEqual(s2["stage"], "已分配")
        self.assertEqual(s3["buyer"], "上海水产批发")
        self.assertEqual(s3["allocated_kg"], 100)
        # 合同与收购商对应关系在分项回执上固化
        self.assertTrue(s1["receipt_no"].startswith("RCV-H8-S1-"))
        self.assertTrue(s2["receipt_no"].startswith("RCV-H8-S2-"))
        check = data["loading_check"]
        target_s2 = next(t for t in check["targets"] if t["contract_code"] == "S2")
        self.assertEqual(target_s2["ownership"], "reserved")
        self.assertEqual(target_s2["live_kg"], 300)
        self.assertIn("可为 S2 先办理装车", target_s2["verdict"])

    # ---------------------------------------------------------- 手工顺序复现冲突
    def test_03_s3_first_then_batch_s1s2_partial_receipts(self) -> None:
        r3 = batch_confirm([{"contract_code": "S3", "requested_kg": 100}], "ref-s3")
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["results"][0]["allocated_kg"], 100)

        r = batch_confirm([
            {"contract_code": "S1", "requested_kg": 500},
            {"contract_code": "S2", "requested_kg": 400},
        ], "ref-s1s2")
        self.assertTrue(r["ok"], r)
        by_contract = {x["contract_code"]: x for x in r["results"]}
        self.assertEqual(by_contract["S1"]["code"], "FULLY_ALLOCATED")
        self.assertEqual(by_contract["S1"]["actual_signable_kg"], 500)
        self.assertEqual(by_contract["S2"]["code"], "PARTIAL_ALLOCATED")
        self.assertEqual(by_contract["S2"]["actual_signable_kg"], 300)
        self.assertEqual(by_contract["S2"]["shortage_kg"], 100)

        state = call("GET", "/api/allocation/state")
        bal = balance(state)
        self.assertEqual(bal["available_kg"], 0)
        self.assertTrue(bal["reconciled"])
        # 查询接口与实际扣减对得上：回执详情中的批次恒等式
        s2 = find_item(state, "S2")
        detail = call("GET", f"/api/allocation/receipts/{s2['receipt_no']}")
        self.assertTrue(detail["ok"])
        self.assertTrue(detail["batch_balance"]["reconciled"])
        self.assertEqual(detail["receipt"]["allocated_kg"], 300)

        contract_s2 = call("GET", "/api/allocation/contracts/S2")
        self.assertEqual(contract_s2["gap_kg"], 100)
        self.assertEqual(contract_s2["signable_now_kg"], 300)
        self.assertTrue(any("缺口 100kg" in step for step in contract_s2["next_steps"]))

    # ---------------------------------------------------------- 幂等重放
    def test_04_same_client_ref_replay_does_not_duplicate(self) -> None:
        body = {
            "batch_code": "H8", "client_ref": "ref-replay", "operator": "t",
            "items": [{"contract_code": "S1", "requested_kg": 500}],
        }
        first = call("POST", "/api/allocation/batch-confirm", body)
        second = call("POST", "/api/allocation/batch-confirm", body)
        self.assertTrue(second.get("replayed"))
        self.assertEqual(first["id"], second["id"])
        state = call("GET", "/api/allocation/state")
        s1_items = [i for i in state["items"] if i["contract_code"] == "S1"]
        self.assertEqual(len(s1_items), 1)
        self.assertEqual(s1_items[0]["allocated_kg"], 500)

    # ---------------------------------------------------------- 并发防重
    def test_05_concurrent_duplicate_batches_single_consumption(self) -> None:
        svc = allocation_service  # 进程内单例（带 RLock）
        errors: list[BaseException] = []

        def submit(i: int) -> dict:
            try:
                return svc.confirm_batch({
                    "batch_code": "H8",
                    "client_ref": f"conc-dup-{i}",
                    "items": [
                        {"contract_code": "S1", "requested_kg": 500},
                        {"contract_code": "S2", "requested_kg": 400},
                    ],
                })
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                raise

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(submit, range(16)))
        self.assertFalse(errors, errors)
        state = call("GET", "/api/allocation/state")
        s1 = [i for i in state["items"] if i["contract_code"] == "S1" and i["receipt_no"]]
        s2 = [i for i in state["items"] if i["contract_code"] == "S2" and i["receipt_no"]]
        self.assertEqual(len(s1), 1)
        self.assertEqual(len(s2), 1)
        self.assertEqual(sum(i["allocated_kg"] for i in s1), 500)
        self.assertEqual(sum(i["allocated_kg"] for i in s2), 400)
        bal = balance(state)
        self.assertEqual(bal["live_reserved_kg"], 900)
        self.assertEqual(bal["available_kg"], 0)

    def test_06_concurrent_race_across_three_contracts_never_oversell(self) -> None:
        # 多个独立服务实例（各自的进程锁）共用同一 sqlite 文件，
        # 真正走 SQLite BEGIN IMMEDIATE 串行化。
        services = [AllocationService(DB_PATH) for _ in range(6)]
        errors: list[BaseException] = []
        barrier = threading.Barrier(12)

        def race(task: tuple[int, str, float]) -> None:
            idx, contract, kg = task
            barrier.wait()
            svc = services[idx % len(services)]
            try:
                svc.confirm_batch({
                    "batch_code": "H8",
                    "client_ref": f"race-{contract}-{idx}",
                    "items": [{"contract_code": contract, "requested_kg": kg}],
                })
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        tasks = [(i, c, kg) for i, (c, kg) in enumerate(
            [("S1", 500), ("S2", 400), ("S3", 100)] * 4)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(race, tasks))
        self.assertFalse(errors, [repr(e) for e in errors])

        state = call("GET", "/api/allocation/state")
        bal = balance(state)
        self.assertTrue(bal["reconciled"])
        self.assertGreaterEqual(bal["total_kg"], bal["live_reserved_kg"] - 0.01)
        self.assertEqual(bal["available_kg"], 0)
        allocated_by_contract = {"S1": 0.0, "S2": 0.0, "S3": 0.0}
        for item in state["items"]:
            if item["status"] != "分配失败":
                allocated_by_contract[item["contract_code"]] += item["allocated_kg"]
        self.assertLessEqual(allocated_by_contract["S1"], 500 + 0.01)
        self.assertLessEqual(allocated_by_contract["S2"], 400 + 0.01)
        self.assertLessEqual(allocated_by_contract["S3"], 100 + 0.01)
        # 总配货恰好不超过 900（需求合计 1000，必有一个合同被部分/失败）
        self.assertAlmostEqual(sum(allocated_by_contract.values()), 900, delta=0.01)
        # 每个合同最多一张有效回执（重复并发被合同级防重拦截）
        for code in ("S1", "S2", "S3"):
            receipts = [i for i in state["items"]
                        if i["contract_code"] == code and i["receipt_no"]]
            self.assertLessEqual(len(receipts), 1, (code, receipts))

    # ---------------------------------------------------------- 签收绑定
    def test_07_s2_proof_cannot_sign_s1(self) -> None:
        batch_confirm([
            {"contract_code": "S1", "requested_kg": 500},
            {"contract_code": "S2", "requested_kg": 400},
        ], "ref-bind")
        state = call("GET", "/api/allocation/state")
        s1 = find_item(state, "S1")
        s2 = find_item(state, "S2")

        sign_s2 = call("POST", f"/api/allocation/receipts/{s2['receipt_no']}/sign", {
            "kg": 400, "proof_no": "PROOF-S2-400", "signer": "福州远洋渔业签收人",
            "buyer": "福州远洋渔业", "contract_code": "S2",
        })
        self.assertTrue(sign_s2["ok"], sign_s2)

        # 拿 S2 的签收凭据去替 S1 签 400kg（即使报送身份写成 S1 的收购商），
        # 必须被签收凭据绑定校验拒绝。
        attack = call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign", {
            "kg": 400, "proof_no": "PROOF-S2-400",
            "buyer": "厦门水产集团", "contract_code": "S1",
        })
        self.assertFalse(attack["ok"])
        self.assertEqual(attack["code"], "PROOF_BINDING_MISMATCH")

        # 收购商身份不符同样拒绝
        wrong_buyer = call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign", {
            "kg": 100, "proof_no": "PROOF-S1-WRONG-BUYER", "buyer": "福州远洋渔业",
        })
        self.assertFalse(wrong_buyer["ok"])

        # S1 用自己的凭据签收 500
        ok_s1 = call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign", {
            "kg": 500, "proof_no": "PROOF-S1-500", "buyer": "厦门水产集团",
        })
        self.assertTrue(ok_s1["ok"], ok_s1)

        state = call("GET", "/api/allocation/state")
        s1_after = find_item(state, "S1")
        s2_after = find_item(state, "S2")
        self.assertEqual(s1_after["signed_kg"], 500)
        self.assertEqual(s2_after["signed_kg"], 400)
        # S1 只有一条签收记录（攻击未产生核销）
        self.assertEqual(len(s1_after["signoffs"]), 1)

        # 同一凭据重放 = 幂等，不重复核销
        replay = call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign", {
            "kg": 500, "proof_no": "PROOF-S1-500", "buyer": "厦门水产集团",
        })
        self.assertTrue(replay.get("replayed"))
        state = call("GET", "/api/allocation/state")
        self.assertEqual(find_item(state, "S1")["signed_kg"], 500)
        self.assertEqual(len(find_item(state, "S1")["signoffs"]), 1)

    # ---------------------------------------------------------- 回执丢失重发
    def test_08_lost_batch_receipt_resend_no_double_writeoff(self) -> None:
        batch_confirm([{"contract_code": "S1", "requested_kg": 500}], "ref-lost")
        state = call("GET", "/api/allocation/state")
        s1 = find_item(state, "S1")
        call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign",
             {"kg": 500, "proof_no": "PROOF-S1-LOST", "buyer": "厦门水产集团"})
        sub_id = s1["submission_id"]

        # 批量回执丢失：整批重发 + 单张重发
        resent_batch = call("POST", f"/api/allocation/submissions/{sub_id}/resend", {})
        self.assertTrue(resent_batch["reissued"])
        resent_one = call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/resend", {})
        self.assertTrue(resent_one["reissued"])
        self.assertGreaterEqual(resent_one["receipt"]["resend_count"], 1)

        # 用相同 client_ref 再次提交批量确认（回执丢失后的客户端重试）
        replay = batch_confirm([{"contract_code": "S1", "requested_kg": 500}], "ref-lost")
        self.assertTrue(replay.get("replayed"))

        state = call("GET", "/api/allocation/state")
        s1_after = find_item(state, "S1")
        self.assertEqual(s1_after["signed_kg"], 500)
        self.assertEqual(s1_after["shipped_kg"], 0)
        self.assertEqual(len(s1_after["signoffs"]), 1)
        self.assertEqual(len([i for i in state["items"] if i["contract_code"] == "S1"]), 1)

        # S2 尚未签的数量仍可单独接着办（新合同 S2 同批）
        batch_confirm([{"contract_code": "S2", "requested_kg": 400}], "ref-s2-later")
        state = call("GET", "/api/allocation/state")
        s2 = find_item(state, "S2")
        self.assertEqual(s2["allocated_kg"], 400)
        self.assertEqual(s2["signed_kg"], 0)
        sign = call("POST", f"/api/allocation/receipts/{s2['receipt_no']}/sign",
                    {"kg": 400, "proof_no": "PROOF-S2-LATER", "buyer": "福州远洋渔业"})
        self.assertTrue(sign["ok"], sign)

    # ---------------------------------------------------------- 分车装车
    def test_09_split_truck_loading_against_sign_credentials(self) -> None:
        call("POST", "/api/allocation/scenario/load")
        state = call("GET", "/api/allocation/state")
        s2 = find_item(state, "S2")
        self.assertEqual(s2["signable_remaining_kg"], 300)
        # 收购商逐条签收 S2 的 300kg
        sign = call("POST", f"/api/allocation/receipts/{s2['receipt_no']}/sign",
                    {"kg": 300, "proof_no": "PROOF-S2-SPLIT", "buyer": "福州远洋渔业"})
        self.assertTrue(sign["ok"], sign)

        # 未签收凭据覆盖的装车被拒（先试 1kg 超额）
        over = call("POST", "/api/allocation/shipments", {
            "receipt_no": s2["receipt_no"], "kg": 301, "truck_no": "TRK-OVER",
        })
        self.assertFalse(over["ok"])

        # 允许分车：180 + 120 两车
        ship1 = call("POST", "/api/allocation/shipments", {
            "receipt_no": s2["receipt_no"], "kg": 180, "truck_no": "闽F-TRK-01",
            "driver": "司机甲", "proof_no": "PROOF-S2-SPLIT",
        })
        self.assertTrue(ship1["ok"], ship1)
        ship2 = call("POST", "/api/allocation/shipments", {
            "receipt_no": s2["receipt_no"], "kg": 120, "truck_no": "闽F-TRK-02",
            "driver": "司机乙",
        })
        self.assertTrue(ship2["ok"], ship2)
        # 相同装车单号重放不重复扣减
        replay_ship = call("POST", "/api/allocation/shipments", {
            "ship_no": ship1["shipment"]["ship_no"], "receipt_no": s2["receipt_no"], "kg": 180,
        })
        self.assertTrue(replay_ship.get("replayed"))

        state = call("GET", "/api/allocation/state")
        s2_after = find_item(state, "S2")
        self.assertEqual(s2_after["shipped_kg"], 300)
        self.assertEqual(s2_after["shippable_kg"], 0)
        self.assertEqual(s2_after["stage"], "已出库")
        self.assertEqual(len(s2_after["shipments"]), 2)
        bal = balance(state)
        self.assertEqual(bal["shipped_kg"], 300)  # 仅 S2 装车
        self.assertTrue(bal["reconciled"])
        # 守恒：已出库300 + 已签收待装0（S2 签完即装）+ 已分配待签收600
        # （S1 的 500 与 S3 的 100 均未签收）+ 可配0 = 900
        self.assertEqual(bal["signed_unshipped_kg"], 0)
        self.assertEqual(bal["unsigned_live_kg"], 600)

        # 再装 S1 的 500（S1 已在 scenario 中分配但未签收——补签收后出库）
        s1 = find_item(state, "S1")
        call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign",
             {"kg": 500, "proof_no": "PROOF-S1-LOAD", "buyer": "厦门水产集团"})
        ship_s1 = call("POST", "/api/allocation/shipments", {
            "receipt_no": s1["receipt_no"], "kg": 500, "truck_no": "闽F-TRK-03",
        })
        self.assertTrue(ship_s1["ok"], ship_s1)
        state = call("GET", "/api/allocation/state")
        bal = balance(state)
        self.assertEqual(bal["shipped_kg"], 800)
        self.assertEqual(bal["signed_unshipped_kg"], 0)
        self.assertEqual(bal["unsigned_live_kg"], 100)  # S3 未签
        self.assertTrue(bal["reconciled"])

    # ---------------------------------------------------------- 300kg 退回重配
    def test_10_same_300kg_can_be_returned_for_reallocation(self) -> None:
        call("POST", "/api/allocation/scenario/load")
        state = call("GET", "/api/allocation/state")
        s2 = find_item(state, "S2")
        check_before = call("GET", "/api/allocation/loading-check?batch_code=H8&contract_code=S2")
        target = next(t for t in check_before["targets"] if t["receipt_no"] == s2["receipt_no"])
        self.assertEqual(target["ownership"], "reserved")

        # 经办人决定把 S2 眼前可发的 300kg 释放回余量池
        released = call("POST", f"/api/allocation/items/{s2['id']}/release",
                         {"kg": 300, "reason": "S2 同意整笔改约，300kg 退回重新分配"})
        self.assertTrue(released["ok"], released)

        check_after = call("GET", "/api/allocation/loading-check?batch_code=H8&contract_code=S2")
        target_after = next(t for t in check_after["targets"] if t["receipt_no"] == s2["receipt_no"])
        self.assertEqual(target_after["ownership"], "returned")
        self.assertEqual(target_after["live_kg"], 0)
        self.assertEqual(check_after["batch"]["available_kg"], 300)

        # 退回的 300 可重新分配给新合同 S4
        call("POST", "/api/allocation/contracts",
             {"code": "S4", "buyer": "宁德新收购商", "variety": "大黄鱼", "demand_kg": 300})
        r4 = batch_confirm([{"contract_code": "S4", "requested_kg": 300}], "ref-s4-realloc")
        self.assertTrue(r4["results"][0]["ok"], r4)
        self.assertEqual(r4["results"][0]["allocated_kg"], 300)

        # S2 原回执已无 live 重量，不能再凭它装车
        ship = call("POST", "/api/allocation/shipments",
                    {"receipt_no": s2["receipt_no"], "kg": 1})
        self.assertFalse(ship["ok"])
        state = call("GET", "/api/allocation/state")
        self.assertEqual(balance(state)["available_kg"], 0)
        self.assertTrue(balance(state)["reconciled"])

    # ---------------------------------------------------------- 改约缺口
    def test_11_s2_gap_reschedule_to_next_batch(self) -> None:
        call("POST", "/api/allocation/scenario/load")
        state = call("GET", "/api/allocation/state")
        s2 = find_item(state, "S2")
        call("POST", f"/api/allocation/receipts/{s2['receipt_no']}/sign",
             {"kg": 300, "proof_no": "PROOF-S2-GAP", "buyer": "福州远洋渔业"})
        call("POST", "/api/allocation/shipments",
             {"receipt_no": s2["receipt_no"], "kg": 300, "truck_no": "闽F-GAP-1"})

        # S2 的 100kg 缺口整笔改约到 H9
        rs = call("POST", "/api/allocation/contracts/S2/reschedule", {
            "kg": 100, "target_batch": "H9", "target_date": "2026-12-18",
            "reason": "S3 先占 100kg 导致 S2 差 100kg，收购商接受整笔改约",
        })
        self.assertTrue(rs["ok"], rs)
        self.assertEqual(rs["reschedule"]["gap_kg"], 100)
        self.assertEqual(rs["reschedule"]["freed_kg"], 0)  # 300 已签收出库，不能回池
        state = call("GET", "/api/allocation/state")
        bal = balance(state)
        self.assertEqual(bal["shipped_kg"], 300)
        self.assertEqual(bal["available_kg"], 0)
        contract = call("GET", "/api/allocation/contracts/S2")
        self.assertEqual(contract["outstanding_kg"], 100)
        self.assertTrue(any("改约" in step or "缺口" in step for step in contract["next_steps"]))

    def test_12_whole_contract_reschedule_frees_unsigned_live(self) -> None:
        call("POST", "/api/allocation/scenario/load")  # S2: 300 未签收，缺口 100
        rs = call("POST", "/api/allocation/contracts/S2/reschedule", {
            "target_batch": "H9", "target_date": "2026-12-20",
            "reason": "收购商接受 S2 整笔改约",
        })
        self.assertTrue(rs["ok"], rs)
        # 默认改约未出库的全部 400：300 为 H8 在配未签重量（腾出回池），100 为缺口
        self.assertEqual(rs["reschedule"]["kg"], 400)
        self.assertEqual(rs["reschedule"]["freed_kg"], 300)
        self.assertEqual(rs["reschedule"]["gap_kg"], 100)
        state = call("GET", "/api/allocation/state")
        s2 = find_item(state, "S2")
        self.assertEqual(s2["rescheduled_kg"], 300)
        self.assertEqual(s2["stage"], "已改约")
        self.assertEqual(balance(state)["available_kg"], 300)

    # ---------------------------------------------------------- 失败合同不回并已出库
    def test_13_later_failed_contract_must_not_return_shipped_weight(self) -> None:
        batch_confirm([
            {"contract_code": "S1", "requested_kg": 500},
            {"contract_code": "S2", "requested_kg": 400},
        ], "ref-full-900")
        state = call("GET", "/api/allocation/state")
        s1 = find_item(state, "S1")
        call("POST", f"/api/allocation/receipts/{s1['receipt_no']}/sign",
             {"kg": 500, "proof_no": "PROOF-S1-SHIP", "buyer": "厦门水产集团"})
        ship = call("POST", "/api/allocation/shipments",
                    {"receipt_no": s1["receipt_no"], "kg": 500, "truck_no": "闽F-FULL-1"})
        self.assertTrue(ship["ok"], ship)

        # 随后 S3 的 100kg 确认失败（批次已空）——“批量中后来失败的合同”
        late = batch_confirm([{"contract_code": "S3", "requested_kg": 100}], "ref-late-fail")
        self.assertFalse(late["results"][0]["ok"])
        self.assertEqual(late["results"][0]["code"], "INSUFFICIENT_BALANCE")

        state = call("GET", "/api/allocation/state")
        bal = balance(state)
        self.assertEqual(bal["available_kg"], 0)          # 没有把 S1 已出库的 500 并回
        self.assertEqual(bal["shipped_kg"], 500)
        self.assertTrue(bal["reconciled"])
        s1_after = find_item(state, "S1")
        self.assertEqual(s1_after["shipped_kg"], 500)

        # 已签收且已出库的 S1 分项不允许释放
        release = call("POST", f"/api/allocation/items/{s1['id']}/release", {"kg": 500})
        self.assertFalse(release["ok"])
        state = call("GET", "/api/allocation/state")
        self.assertEqual(find_item(state, "S1")["released_kg"], 0)

    # ---------------------------------------------------------- 台账勾稽
    def test_14_all_receipts_ledger_invariants(self) -> None:
        call("POST", "/api/allocation/scenario/load")
        state = call("GET", "/api/allocation/state")
        for item in state["items"]:
            if not item["receipt_no"]:
                continue
            self.assertLessEqual(item["signed_kg"], item["allocated_kg"] + 0.01)
            self.assertLessEqual(item["shipped_kg"], item["signed_kg"] + 0.01)
            self.assertLessEqual(
                item["released_kg"] + item["rescheduled_kg"],
                item["allocated_kg"] + 0.01)
            detail = call("GET", f"/api/allocation/receipts/{item['receipt_no']}")
            self.assertTrue(detail["ok"])
            # 回执内签收记录合计 == 台账 signed_kg
            sign_sum = round(sum(s["kg"] for s in detail["receipt"]["signoffs"]), 3)
            self.assertAlmostEqual(sign_sum, detail["receipt"]["signed_kg"], delta=0.01)
            ship_sum = round(sum(s["kg"] for s in detail["receipt"]["shipments"]), 3)
            self.assertAlmostEqual(ship_sum, detail["receipt"]["shipped_kg"], delta=0.01)
        for b in state["batches"]:
            self.assertTrue(b["reconciled"], b)


if __name__ == "__main__":
    unittest.main(verbosity=2)
