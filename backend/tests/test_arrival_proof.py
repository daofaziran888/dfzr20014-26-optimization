"""到货补证回执 A19 全流程确定性测试。

用独立临时库（到货上下文 + 通用 workbench 库）逐拍复现任务场景：
A19 受理 12 件 → 更正第 12 件 → 补证回执可入库 11 → 最后货位保留 →
B20 申请排队 → 原受理号确认前 11 件（核账 11）→ 模拟重启 →
中转补报无效/终点补报有效且资格去重 → P01 移入仓内腾出 CW-01 →
P12 卸入 CW-01 沿原受理补收重试 → QS-A19 增至 12 件核账、
B20 沿原申请续办取得 CW-12 → 按原签收编号核对货位与核账。
"""
from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from app.services.arrival_proof import ArrivalProofService


class ArrivalProofScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["ARRIVAL_DB"] = str(root / "arrival.sqlite3")
        os.environ["WORKBENCH_DB"] = str(root / "workbench.sqlite3")

        from app.store import store, _txn_ctx
        from app.seed import SEED_ROWS
        _txn_ctx.set(None)
        store.path = Path(os.environ["WORKBENCH_DB"])
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

        from app.services.arrival_proof import ArrivalProofService
        self.svc = ArrivalProofService()
        self.WH = "WH-WH01"
        self.CD = "WH-CD01"

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    def test_a19_full_journey_with_restart_and_queue_continuation(self):
        from app.services.arrival_proof import ArrivalError
        from app.store import store

        svc = self.svc
        WH, CD = self.WH, self.CD

        # ── 1. 纸单登记：A19（武汉终点仓）、B20（另一票）、其他仓同名 A19 ──
        a19 = svc.register_paper({
            "纸单编号": "A19", "终点仓编号": WH, "终点仓名称": "武汉终点仓",
            "关联运单": "WAYB-A19", "货主": "华中货主",
            "收货员编号": "C-REC-LX", "申报件数": 12,
        })
        self.assertTrue(a19["created"])
        svc.register_paper({
            "纸单编号": "B20", "终点仓编号": WH, "终点仓名称": "武汉终点仓",
            "关联运单": "WAYB-B20", "货主": "华东货主",
            "收货员编号": "C-REC-LX", "申报件数": 1,
        })
        svc.register_paper({
            "纸单编号": "A19", "终点仓编号": CD, "终点仓名称": "成都终点仓",
            "收货员编号": "C-REC-CF", "申报件数": 12,
        })
        again = svc.register_paper({
            "纸单编号": "A19", "终点仓编号": WH, "收货员编号": "C-REC-LX", "申报件数": 12,
        })
        self.assertFalse(again["created"])  # 同仓同纸单幂等
        self.assertEqual(len(svc.list_qualifications()), 3)

        # ── 2. 最终货台卸下 11 件，自动占据 CW-01..CW-11；第 12 件在车上 ──
        unload = svc.record_unloads({
            "纸单编号": "A19", "仓库编号": WH,
            "实际卸货件数": 11, "货位分配": "自动",
        })
        self.assertEqual(len(unload["卸货明细"]), 11)
        slots = {s["slot_no"]: s for s in svc.list_slots(WH)}
        for i in range(1, 12):
            self.assertEqual(slots[f"CW-{i:02d}"]["status"], "占用")
            self.assertEqual(slots[f"CW-{i:02d}"]["piece_code"], f"A19-P{i:02d}")
        self.assertEqual(slots["CW-12"]["status"], "空闲")

        # 另一票 B20 的一件已卸、凭证齐备，但先不占货位
        svc.record_unloads({
            "纸单编号": "B20", "仓库编号": WH, "件号": ["B20-P01"], "货位分配": "不分配",
        })

        # ── 3. 当班收货员凭 A19 提交 12 件入库，取得原受理号 ──
        acc = svc.create_acceptance({
            "纸单编号": "A19", "仓库编号": WH,
            "收货员编号": "C-REC-LX", "提交件数": 12,
        })
        accept_no = acc["accept_no"]
        self.assertEqual(accept_no, "SL-A19-001")
        slots = {s["slot_no"]: s for s in svc.list_slots(WH)}
        self.assertEqual(slots["CW-01"]["accept_no"], accept_no)

        # 其他仓收货员不能确认本笔交付（相同纸单编号无效）
        with self.assertRaises(ArrivalError) as ctx:
            svc.confirm_delivery(accept_no, {"收货员编号": "C-REC-CF"})
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("其他仓", ctx.exception.message)

        # ── 4. 核验员更正第 12 件 → 到货补证回执：可入库 11、待补 1 ──
        corr = svc.correct_unloading({
            "受理号": accept_no, "核验员编号": "C-VERIFY-ZH",
            "实际卸货件数": 11, "仍在车上件数": 1,
            "更正件号": ["A19-P12"],
            "更正原因": "第12件还在车上，司机离线，无终点凭证",
        })
        receipt = corr["receipt"]
        self.assertEqual(receipt["receipt_no"], "BZ-A19-001")
        self.assertEqual(receipt["qualified_qty"], 11)
        self.assertEqual(receipt["pending_qty"], 1)
        self.assertEqual(receipt["status"], "待补证")
        self.assertIn("办确认", receipt["next_step"])
        self.assertIn("补证", receipt["next_step"])
        acc_now = svc.get_acceptance(accept_no)
        p12 = next(p for p in acc_now["pieces"] if p["piece_code"] == "A19-P12")
        self.assertEqual(p12["location_state"], "车上")
        self.assertEqual(p12["proof_ok"], 0)
        p11 = next(p for p in acc_now["pieces"] if p["piece_code"] == "A19-P11")
        self.assertEqual(p11["proof_ok"], 1)
        self.assertIn("终点仓核实纸单", p11["proof_source"])

        # ── 5. 仓库按政策为已受理未核完的 A19 保留最后货位 CW-12 ──
        reserved = svc.reserve_slot({
            "受理号": accept_no, "货位编号": "CW-12", "预留件号": "A19-P12",
        })
        self.assertEqual(reserved["slot"]["status"], "预留")

        # ── 6. B20 申请最后货位：此刻不能入库，进入续办队列 ──
        applied = svc.apply_slot({
            "纸单编号": "B20", "仓库编号": WH, "货位编号": "CW-12", "件数": 1,
        })
        self.assertFalse(applied["能否入库"])
        self.assertEqual(applied["状态"], "排队中")
        req_no = applied["request"]["request_no"]
        self.assertEqual(req_no, "SQ-B20-001")
        self.assertEqual(applied["排队位置"], 1)
        b_acc_no = applied["request"]["accept_no"]
        # 预留是有效占用：B 的受理再申请 CW-12 被拒（排他）
        with self.assertRaises(ArrivalError) as ctx2:
            svc.reserve_slot({"受理号": b_acc_no, "货位编号": "CW-12"})
        self.assertEqual(ctx2.exception.status_code, 409)
        # 队列在无空位时泵不动
        pump = svc.pump_queue()
        self.assertEqual(pump["processed"], [])
        self.assertEqual(pump["剩余排队"], 1)

        # ── 7. 用 A19 原受理号确认前 11 件，生成原签收编号 QS-A19 ──
        conf = svc.confirm_delivery(accept_no, {"收货员编号": "C-REC-LX"})
        self.assertEqual(conf["sign_no"], "QS-A19")
        self.assertEqual(conf["本次确认件数"], 11)
        self.assertEqual(conf["累计签收件数"], 11)
        self.assertEqual(conf["总件数"], 12)
        self.assertEqual(conf["签收状态"], "部分签收")
        self.assertEqual(conf["可核账件数"], 11)
        # 重复确认幂等：不新增核账记录
        conf_again = svc.confirm_delivery(accept_no, {"收货员编号": "C-REC-LX"})
        self.assertEqual(conf_again["本次确认件数"], 0)
        self.assertEqual(conf_again["可核账件数"], 11)

        # ── 8. 第 12 件真正卸货前：A19 只能核账 11 件 ──
        recon = svc.list_reconciliations(sign_no="QS-A19")
        self.assertEqual(recon["核账件数"], 11)
        trace_before = svc.get_signoff("QS-A19")
        self.assertEqual(trace_before["核账件数"], 11)
        self.assertEqual(trace_before["到货资格数"], 1)
        # 既有 waybill/receipt 模块被正确投影：部分签收而非整票已签收
        wb = next(w for w in store.rows("waybill") if w.get("登记编号") == "WAYB-A19")
        self.assertIn("部分签收", wb["签收状态"])
        legacy_receipt = next(r for r in store.rows("receipt") if r.get("登记编号") == "QS-A19")
        self.assertEqual(legacy_receipt["status"], "已确认")
        self.assertEqual(legacy_receipt["运单号"], str(wb["id"]))

        # ── 9. 仓库服务重启：新服务实例读同一持久化库，状态完整 ──
        svc2 = ArrivalProofService()
        overview = svc2.overview()
        self.assertEqual(overview["签收编号"], 1)
        self.assertEqual(overview["补证回执"], 1)
        self.assertEqual(svc2.get_acceptance(accept_no)["proof_receipt_no"], "BZ-A19-001")
        self.assertEqual(svc2.get_signoff("QS-A19")["确认件数"], 11)

        # ── 10. 司机重启后依次补报：中转无效、终点有效、重复上报去重 ──
        r_transit = svc2.record_report({
            "纸单编号": "A19", "仓库编号": WH, "上报节点": "中转站",
            "司机": "老周", "坐标": "长沙中转场", "上报时间": "2026-12-03 08:10",
        })
        self.assertFalse(r_transit["valid_final_proof"])
        self.assertEqual(r_transit["到货资格数"], 1)
        r_endpoint = svc2.record_report({
            "纸单编号": "A19", "仓库编号": WH, "上报节点": "终点",
            "司机": "老周", "坐标": "武汉终点仓", "上报时间": "2026-12-03 09:05",
        })
        self.assertTrue(r_endpoint["valid_final_proof"])
        self.assertIn("A19-P12", r_endpoint["补齐凭证件号"])
        self.assertEqual(r_endpoint["到货资格数"], 1)
        r_dup = svc2.record_report({
            "纸单编号": "A19", "仓库编号": WH, "上报节点": "终点",
            "司机": "老周", "坐标": "武汉终点仓", "上报时间": "2026-12-03 09:05",
        })
        self.assertFalse(r_dup["created"])
        a19_qual = next(q for q in svc2.list_qualifications() if q["qual_key"] == f"A19@{WH}")
        self.assertEqual(a19_qual["report_count"], 2)  # 中转 + 终点（重复不计）

        # ── 11. 前 11 件中的 P01 从货台移入仓内，腾出 CW-01 ──
        moved = svc2.move_piece_internal({
            "受理号": accept_no, "件号": "A19-P01", "目标仓内货位": "IN-A-01",
        })
        self.assertEqual(moved["腾出貨台货位"], "CW-01")
        slots = {s["slot_no"]: s for s in svc2.list_slots(WH)}
        self.assertEqual(slots["CW-01"]["status"], "空闲")
        self.assertEqual(slots["CW-12"]["status"], "预留")

        # ── 12. 第 12 件实际卸入腾出的 CW-01；库管沿原受理补收并重试 ──
        ul12 = svc2.record_unloads({
            "纸单编号": "A19", "仓库编号": WH, "件号": ["A19-P12"], "货位编号": "CW-01",
        })
        self.assertEqual(ul12["卸货明细"][0]["货位"], "CW-01")
        retry = svc2.supplement_retry(accept_no, {
            "操作人编号": "C-KEEPER-WK", "补收件号": ["A19-P12"],
        })
        self.assertEqual(retry["补收"]["sign_no"], "QS-A19")  # 始终原签收编号
        self.assertEqual(retry["补收"]["累计签收件数"], 12)
        self.assertEqual(retry["补收"]["可核账件数"], 12)
        self.assertEqual(retry["receipt"]["status"], "已补证办结")
        self.assertIn("CW-12", retry["释放预留货位"])
        # 队列中的 B20 沿原申请续办：分到 CW-12 并自动完成入库确认
        self.assertEqual(len(retry["queue"]["processed"]), 1)
        cont = retry["queue"]["processed"][0]
        self.assertEqual(cont["申请号"], req_no)
        self.assertEqual(cont["货位"], "CW-12")
        self.assertTrue(cont["已入库"])
        self.assertEqual(retry["queue"]["剩余排队"], 0)

        # ── 13. 按原签收编号核对两票关联货位与核账记录 ──
        t_a = svc2.get_signoff("QS-A19")
        self.assertEqual(t_a["核账件数"], 12)
        self.assertEqual(t_a["确认件数"], 12)
        loc_a = {x["件号"]: x for x in t_a["件与货位"]}
        self.assertEqual(loc_a["A19-P01"]["当前位置"], "IN-A-01")
        self.assertEqual(loc_a["A19-P01"]["区域"], "仓内")
        self.assertEqual(loc_a["A19-P12"]["当前位置"], "CW-01")
        self.assertEqual(loc_a["A19-P02"]["当前位置"], "CW-02")
        self.assertEqual(loc_a["A19-P11"]["当前位置"], "CW-11")
        # 迟到报站没有多产生收货资格
        self.assertEqual(t_a["到货资格数"], 1)
        self.assertEqual(t_a["补报次数"], 2)

        slots = svc2.list_slots(WH)
        active = [s for s in slots if s["status"] != "空闲"]
        self.assertEqual(len(active), 12)  # 12 个货位全部有效占用且互不重叠
        seen: dict[str, str] = {}
        for s in slots:
            if s["status"] != "空闲":
                self.assertNotIn(s["slot_no"], seen)
                seen[s["slot_no"]] = s["piece_code"]
        self.assertEqual(seen["CW-01"], "A19-P12")
        self.assertEqual(seen["CW-12"], "B20-P01")
        self.assertEqual(seen["CW-02"], "A19-P02")

        t_b = svc2.get_signoff("QS-B20")
        self.assertEqual(t_b["核账件数"], 1)
        self.assertEqual(t_b["确认件数"], 1)
        self.assertEqual(t_b["件与货位"][0]["当前位置"], "CW-12")
        queue_rows = svc2.list_queue()
        bq = next(r for r in queue_rows if r["request_no"] == req_no)
        self.assertEqual(bq["status"], "已入库")
        self.assertEqual(bq["slot_no"], "CW-12")

        # 通用模块中的运单最终为整票签收（数量由补证流程驱动到达 12/12）
        wb_after = next(w for w in store.rows("waybill") if w.get("登记编号") == "WAYB-A19")
        self.assertEqual(wb_after["签收状态"], "已签收")
        wb_b = next(w for w in store.rows("waybill") if w.get("登记编号") == "WAYB-B20")
        self.assertEqual(wb_b["签收状态"], "已签收")

        # ── 14. 历史已签收运单按原回执编号读取（种子 RECE-0001 / 运单2 已签收）──
        legacy = svc2.get_signoff("RECE-0001")
        self.assertEqual(legacy["来源"], "历史签收回执（原回执读取）")
        self.assertEqual(legacy["关联运单"]["签收状态"], "已签收")

        # 通用资源适配器可用
        entries, total = svc2.list_entries(page=1, size=50)
        self.assertGreaterEqual(total, 1)
        rid = entries[0]["id"]
        updated, msg = svc2.run_action(rid, "确认补证")
        self.assertIsNotNone(updated)
        self.assertIn("已", msg)

    def test_verified_shipment_takes_free_slot_under_verified_first_policy(self):
        """仓库也允许把空位直接交给已验的货：无保留时申请即分配，不必排队。"""
        svc = self.svc
        WH = self.WH
        svc.register_paper({"纸单编号": "C30", "终点仓编号": WH, "申报件数": 3,
                            "收货员编号": "C-REC-LX"})
        svc.record_unloads({"纸单编号": "C30", "仓库编号": WH,
                            "实际卸货件数": 3, "货位分配": "自动"})  # CW-01..03
        svc.register_paper({"纸单编号": "D40", "终点仓编号": WH, "申报件数": 1,
                            "收货员编号": "C-REC-LX"})
        svc.record_unloads({"纸单编号": "D40", "仓库编号": WH,
                            "件号": ["D40-P01"], "货位分配": "不分配"})
        applied = svc.apply_slot({"纸单编号": "D40", "仓库编号": WH, "货位编号": "CW-04"})
        self.assertTrue(applied["能否入库"])
        self.assertEqual(applied["状态"], "已分配")
        self.assertEqual(applied["分配货位"], "CW-04")

        # 仅有预约时间的上报不是终证，且不新增资格
        rep = svc.record_report({"纸单编号": "D40", "仓库编号": WH, "上报节点": "预约",
                                 "上报时间": "2026-12-03 10:00"})
        self.assertFalse(rep["valid_final_proof"])
        self.assertEqual(rep["到货资格数"], 1)

    def test_generic_module_endpoint_contract(self):
        """arrival_proof 作为通用模块：登记缺证回执 → 查询 → 动作。"""
        svc = self.svc
        entry, missing = svc.create_entry({
            "纸单编号": "E50", "缺证原因": "司机离线无终点凭证",
            "可入库数量": 0, "待补数量": 2,
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)
        rows, total = svc.list_entries(keyword="E50")
        self.assertEqual(total, 1)
        fetched = svc.get_entry(entry["id"])
        self.assertEqual(fetched["paper_no"], "E50")
        done, msg = svc.run_action(entry["id"], "确认补证")
        self.assertEqual(done["status"], "已补证办结")
        self.assertIn("确认补证", msg)
        bad, bad_msg = svc.run_action(entry["id"], "不存在的动作")
        self.assertIsNone(bad)
        self.assertIn("不属于", bad_msg)


if __name__ == "__main__":
    unittest.main()
