"""单块擦除上限（erase cap）专项测试。

覆盖任务要求的三个自测场景：
1. 只剩最后一次擦除时的写入结果（擦到上限的最后一次回收 + 耗尽块空页继续写）；
2. 当前回收候选不可用时继续找下一块，另一块仍能回收成功；
3. 冷数据搬移遇到耗尽源块：全部耗尽时原子失败并保留映射/计数；
   首选源块耗尽时跳过并改选合格源块成功。

另含：上限接口校验、页面/快照字段、全候选耗尽时写入原子失败、
以及“按擦后规则判断”在 deactivate 策略下的对照行为。
"""

import unittest

from app import app, engine
from wearlevel import BLOCK_SIZE, POLICY_DEACTIVATE


def occupy(block, lpn_start: int, state: str = "valid", cold: bool = False) -> None:
    """把块的 8 个页全部占用为指定状态（测试布景用，直接操作模型）。"""
    for i in range(BLOCK_SIZE):
        page = engine._new_page(lpn_start + i, f"布景数据 {block.id}-{i}", cold)
        page["state"] = state
        block.pages[i] = page


class EraseLimitTest(unittest.TestCase):
    def setUp(self):
        engine.reset()
        self.client = app.test_client()

    # ---------------------------------------------------------------- helpers
    def state(self):
        return self.client.get("/api/state").get_json()

    def block(self, state, bid):
        return next(b for b in state["blocks"] if b["id"] == bid)

    def set_limit(self, limit):
        return self.client.post("/api/erase-limit", json={"limit": limit})

    def migrate(self, threshold=20):
        res = self.client.post("/api/migrate", json={"threshold": threshold})
        return res.status_code, res.get_json()

    def read(self, lpn):
        return self.client.get(f"/api/read?lpn={lpn}").get_json()

    def write(self, lpn, content, cold=False):
        return self.client.post(
            "/api/write", json={"lpn": lpn, "content": content, "cold": cold}
        ).get_json()

    def stage_full_normal_pool(self):
        """普通写入池 6 个块全部写满（每页都被布景占用，无 None 空页）。"""
        for n, bid in enumerate(("B04", "B05", "B06", "B07", "B08", "B09")):
            occupy(engine._block(bid), 9000 + n * 100, "valid", cold=False)

    # ------------------------------------------------- 场景 1：最后一次擦除
    def test_scenario1_write_on_last_erase_reaches_cap_and_uses_free_pages(self):
        # 统一上限 10；把普通池布景为“全满”，唯一可回收候选 B08 恰好剩 1 次。
        self.assertEqual(self.set_limit(10).status_code, 200)
        self.stage_full_normal_pool()
        victim = engine._block("B08")
        victim.erase_count = 9          # 9 / 10：只剩最后一次擦除
        for p in victim.pages:          # 8 页全部 obsolete → valid_count == 0
            p["state"] = "obsolete"

        result = self.write(8001, "最后一次擦除后的写入", cold=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["block"], "B08")
        self.assertEqual(result["page"], 0)
        self.assertTrue(result["reclaimed"])
        self.assertTrue(result["cap_reached"])
        self.assertEqual(result["block_erase_before"], 9)
        self.assertEqual(result["block_erase"], 10)
        self.assertEqual(result["erase_limit"], 10)
        self.assertEqual(result["erase_remaining"], 0)

        state = self.state()
        b08 = self.block(state, "B08")
        self.assertEqual(b08["erase"], 10)
        self.assertEqual(b08["erase_limit"], 10)
        self.assertEqual(b08["erase_remaining"], 0)
        self.assertTrue(b08["exhausted"])
        self.assertEqual(b08["cap_state"], "exhausted")
        self.assertEqual(b08["writable_free"], 7)  # 擦出 8 页，p0 被本笔占用
        self.assertEqual(self.read(8001)["block"], "B08")

        # 耗尽块的空页继续可用：下一笔普通写入应直接追加到 B08/p1，不再擦除。
        second = self.write(8002, "耗尽块空页继续写", cold=False)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["block"], "B08")
        self.assertEqual(second["page"], 1)
        self.assertFalse(second["reclaimed"])
        self.assertEqual(engine._block("B08").erase_count, 10)

        # 把 B08 剩余空页补满（p2..p7 共 6 页）后，池中再无可回收块。
        for lpn in range(8003, 8009):
            r = self.write(lpn, f"补满耗尽块 {lpn}", cold=False)
            self.assertTrue(r["ok"], r)
        blocked = self.write(8099, "池满且无回收候选", cold=False)
        self.assertFalse(blocked["ok"])
        self.assertIn("没有零有效页的可回收块", blocked["error"])
        self.assertEqual(engine._block("B08").erase_count, 10)
        self.assertFalse(self.read(8099).get("found"))

    # --------------------------------------- 场景 2：候选不可用，另一块可回收
    def test_scenario2_skip_exhausted_candidate_and_reclaim_another_block(self):
        # 默认上限 64；用“每块独立上限”布景出排序最靠前但已耗尽的候选 A。
        self.stage_full_normal_pool()
        candidate_a = engine._block("B08")   # 回收排序 (erase, id) 中排最前
        candidate_a.erase_count = 10
        candidate_a.erase_limit = 10         # 已耗尽，禁止再擦
        for p in candidate_a.pages:
            p["state"] = "obsolete"

        candidate_b = engine._block("B07")  # 另一个零有效页候选，仍可回收
        candidate_b.erase_count = 37
        candidate_b.erase_limit = 64
        for p in candidate_b.pages:
            p["state"] = "obsolete"

        counts_before = {b.id: b.erase_count for b in engine.blocks}
        result = self.write(9001, "跳过耗尽候选后落到 B07", cold=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["block"], "B07")
        self.assertEqual(result["page"], 0)
        self.assertTrue(result["reclaimed"])
        self.assertEqual(result["block_erase_before"], 37)
        self.assertEqual(result["block_erase"], 38)

        # 耗尽的首选候选 B08 未被擦除，计数与 obsolete 页原样保留。
        self.assertEqual(engine._block("B08").erase_count, counts_before["B08"])
        self.assertEqual(engine._block("B08").erase_count, 10)
        self.assertTrue(engine._block("B08").is_exhausted())
        self.assertEqual(
            sum(1 for p in engine._block("B08").pages if p and p["state"] == "obsolete"),
            BLOCK_SIZE,
        )
        self.assertEqual(self.read(9001)["block"], "B07")

        # 事件日志应记录“跳过候选并继续”。
        actions = " ".join(e["detail"] for e in engine.events)
        self.assertIn("B08", actions)
        self.assertIn("继续寻找", actions)

    # --------------------------------- 场景 3a：搬移遇到耗尽源块，失败保状态
    def test_scenario3a_migration_meets_exhausted_source_fails_atomically(self):
        # 统一上限 8：首选冷源 B00（erase=8）恰好耗尽，其余冷源擦除次数更高也耗尽。
        self.assertEqual(self.set_limit(8).status_code, 200)
        before = self.state()
        b00_before = self.block(before, "B00")
        b06_before = self.block(before, "B06")

        code, result = self.migrate(20)
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "none")
        self.assertIn("B00", result["message"])
        self.assertIn("上限", result["message"])
        blocked_ids = {x["id"] for x in result["cap_blocked_sources"]}
        self.assertEqual(blocked_ids, {"B00", "B01", "B02", "B03"})
        b00_info = next(x for x in result["cap_blocked_sources"] if x["id"] == "B00")
        self.assertEqual(b00_info["remaining"], 0)

        after = self.state()
        b00 = self.block(after, "B00")
        b06 = self.block(after, "B06")
        # 原映射、数据、擦除计数、池归属全部不变。
        self.assertEqual(b00["erase"], b00_before["erase"])
        self.assertEqual(b00["erase"], 8)
        self.assertEqual(b00["valid"], 6)
        self.assertEqual(b00["pool"], "cold")
        self.assertTrue(b00["exhausted"])
        self.assertEqual(b00["erase_remaining"], 0)
        self.assertEqual(b06["erase"], b06_before["erase"])
        self.assertEqual(b06["erase"], 62)
        self.assertTrue(b06["empty"])
        for lpn in (1, 2, 3, 4, 5, 6):
            page = self.read(lpn)
            self.assertEqual(page["block"], "B00", f"L{lpn} 映射应仍在 B00")

    # ------------------------------ 场景 3b：首选耗尽源被跳过，改选合格源
    def test_scenario3b_migration_skips_exhausted_preferred_source(self):
        # 仅把排序最靠前的冷源 B00 的自身上限设为 8（erase=8 → 耗尽），
        # 其余块保持默认上限 64。
        engine._block("B00").erase_limit = 8

        code, result = self.migrate(20)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["status"], "success")
        # B00 被上限规则剔除后，合格排序第一是 B01 → 最高擦除空目标 B06。
        self.assertEqual(result["source"], "B01")
        self.assertEqual(result["target"], "B06")
        self.assertIn("B00", [x["id"] for x in result["cap_blocked_sources"]])
        self.assertEqual(result["source_erase_before"], 13)
        self.assertEqual(result["source_erase_after"], 14)

        after = self.state()
        b00 = self.block(after, "B00")
        b01 = self.block(after, "B01")
        b06 = self.block(after, "B06")
        # 耗尽的 B00 未被擦，6 个冷页映射原样保留（仍可读）。
        self.assertEqual(b00["erase"], 8)
        self.assertEqual(b00["valid"], 6)
        self.assertEqual(b00["pool"], "cold")
        self.assertTrue(b00["exhausted"])
        for lpn in (1, 2, 3, 4, 5, 6):
            self.assertEqual(self.read(lpn)["block"], "B00")
        # B01 搬移成功：擦一次 13→14 并转入普通池；L7–L9 落到 B06。
        self.assertEqual(b01["erase"], 14)
        self.assertEqual(b01["pool"], "normal")
        self.assertEqual(b01["valid"], 0)
        self.assertEqual(b06["pool"], "cold")
        self.assertEqual(b06["valid"], 3)
        for lpn in (7, 8, 9):
            page = self.read(lpn)
            self.assertEqual(page["block"], "B06")
            self.assertTrue(page["cold"])

    # ------------------------------------------------- 接口与页面字段
    def test_erase_limit_api_validation_and_snapshot_fields(self):
        res = self.set_limit(9)
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["erase_limit"], 9)
        state = self.state()
        self.assertEqual(state["erase_limit"], 9)
        self.assertEqual(state["stats"]["erase_limit"], 9)
        b00 = self.block(state, "B00")
        self.assertEqual(b00["erase_limit"], 9)
        self.assertEqual(b00["erase_remaining"], 1)  # 8 → 上限 9
        self.assertEqual(b00["cap_state"], "last")
        self.assertFalse(b00["exhausted"])
        self.assertIn("writable_free", b00)
        self.assertIn("exhausted_policy_label", state)

        for bad in (0, -3, 10001):
            bad_res = self.set_limit(bad)
            self.assertEqual(bad_res.status_code, 400, bad)
            self.assertFalse(bad_res.get_json()["ok"])
        self.assertEqual(
            self.client.post("/api/erase-limit", json={"limit": "abc"}).status_code,
            400,
        )
        # 非法上限不应改变当前生效值。
        self.assertEqual(self.state()["erase_limit"], 9)

    def test_index_page_documents_cap_rules_and_controls(self):
        html = self.client.get("/").get_data(as_text=True)
        for expected in (
            "擦除上限与耗尽规则",
            'id="eraseLimit"',
            'id="eraseLimitBtn"',
            "单块擦除上限",
            "剩余可擦",
            "可写空页",
            "耗尽块的空闲页",
            "继续找下一个合格块",
            "原逻辑映射与所有擦除计数保留",
        ):
            self.assertIn(expected, html, f"页面缺少规则说明/控件：{expected}")

    # --------------------- 全候选耗尽：写入失败且计数/布景页原样保留
    def test_write_fails_atomically_when_all_reclaim_candidates_exhausted(self):
        normal_ids = ("B04", "B05", "B06", "B07", "B08", "B09")
        for idx, bid in enumerate(normal_ids):
            b = engine._block(bid)
            cap = 20 + idx
            b.erase_limit = cap
            b.erase_count = cap  # 每个候选都恰好耗尽
            occupy(b, 9200 + idx * 10, "obsolete", cold=False)

        counts_before = {bid: engine._block(bid).erase_count for bid in normal_ids}
        result = engine.write(9998, "全部回收候选都耗尽", cold=False)
        self.assertFalse(result["ok"])
        self.assertIn("擦除上限", result["error"])
        self.assertEqual(
            {bid: engine._block(bid).erase_count for bid in normal_ids}, counts_before
        )
        self.assertIsNone(engine.read(9998))
        for bid in normal_ids:
            b = engine._block(bid)
            self.assertEqual(
                sum(1 for p in b.pages if p and p["state"] == "obsolete"), BLOCK_SIZE
            )

        # HTTP 层同样返回 400 且不产生写入。
        http = self.write(9997, "HTTP 层同样失败", cold=False)
        self.assertFalse(http["ok"])
        self.assertIsNone(engine.read(9997))

    # ---- 对照：若采用“随块停用”策略，擦到上限的候选擦后接不住 → 不擦、跳过
    def test_last_erase_candidate_rejected_under_deactivate_policy(self):
        engine.exhausted_policy = POLICY_DEACTIVATE
        engine.set_erase_limit(10)
        self.stage_full_normal_pool()
        victim = engine._block("B08")
        victim.erase_count = 9  # 再擦一次恰好到 10
        for p in victim.pages:
            p["state"] = "obsolete"

        result = engine.write(8100, "停用策略下不应落到该块", cold=False)
        self.assertFalse(result["ok"])
        self.assertIn("随块停用", result["error"])
        # 关键：判断发生在擦除之前，最后一次擦除没有被消耗。
        self.assertEqual(engine._block("B08").erase_count, 9)
        self.assertEqual(
            sum(1 for p in engine._block("B08").pages if p and p["state"] == "obsolete"),
            BLOCK_SIZE,
        )
        self.assertIsNone(engine.read(8100))


if __name__ == "__main__":
    unittest.main()
