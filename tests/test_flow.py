"""端到端接口测试：搬页成功、搬页失败回滚、重试及后续写入。"""

import unittest

from app import app, engine


class WearLevelFlowTest(unittest.TestCase):
    def setUp(self):
        engine.reset()
        self.client = app.test_client()

    # ---------------------------------------------------------------- helpers
    def state(self):
        return self.client.get("/api/state").get_json()

    def block(self, state, bid):
        return next(b for b in state["blocks"] if b["id"] == bid)

    def migrate(self, threshold=20):
        res = self.client.post("/api/migrate", json={"threshold": threshold})
        return res.status_code, res.get_json()

    def read(self, lpn):
        return self.client.get(f"/api/read?lpn={lpn}").get_json()

    def write(self, lpn, content, cold=False):
        return self.client.post(
            "/api/write", json={"lpn": lpn, "content": content, "cold": cold}
        ).get_json()

    # ---------------------------------------------------------------- 场景
    def test_seed_has_cold_blocks_with_distinct_wear(self):
        state = self.state()
        cold = [b for b in state["blocks"] if b["pool"] == "cold"]
        self.assertEqual(len(cold), 4)
        self.assertNotEqual(
            {b["erase"] for b in cold}, {1}, "冷数据块擦除次数应各不相同"
        )
        self.assertEqual(state["stats"]["cold_count"], 16)
        self.assertEqual(state["stats"]["logical_count"], 16 + 9)

    def test_threshold_selects_low_wear_source_and_empty_high_wear_target(self):
        state = self.state()
        pair = state["pairs"][0]
        self.assertEqual(pair["source_id"], "B00")
        self.assertEqual(pair["target_id"], "B06")
        self.assertEqual(pair["target_erase"] - pair["source_erase"], 54)
        self.assertEqual(pair["pages"], 6)
        # 阈值提高到 63 后不应再有合格组合
        res = self.client.post("/api/migrate", json={"threshold": 63})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["status"], "none")

    def test_successful_migration_switches_mapping_and_erases_source(self):
        before = self.state()
        source = self.block(before, "B00")
        pages = [(p["lpn"], p["content"]) for p in source["pages"] if p["state"] == "valid"]

        code, result = self.migrate(20)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["pages_moved"], 6)

        after = self.state()
        b00 = self.block(after, "B00")
        b06 = self.block(after, "B06")
        # 源块：擦除次数 +1，全空，转入普通池
        self.assertEqual(b00["erase"], source["erase"] + 1)
        self.assertEqual(b00["pool"], "normal")
        self.assertEqual(b00["valid"], 0)
        # 目标块：承载全部冷数据页，余页留给冷数据
        self.assertEqual(b06["pool"], "cold")
        self.assertEqual(b06["valid"], 6)
        self.assertEqual(b06["free"], 2)
        # 每个逻辑页映射到目标块，内容不变
        for lpn, content in pages:
            page = self.read(lpn)
            self.assertEqual(page["block"], "B06")
            self.assertEqual(page["content"], content)
            self.assertEqual(page["cold"], True)
        # 本次搬页数展示
        self.assertEqual(after["stats"]["last_moved"], 6)
        self.assertEqual(after["stats"]["total_moved"], 6)

    def test_migration_leaves_other_blocks_untouched(self):
        before = self.state()
        self.migrate(20)
        after = self.state()
        for bid in ("B01", "B02", "B03", "B04", "B05", "B07", "B08", "B09"):
            self.assertEqual(
                self.block(before, bid)["erase"], self.block(after, bid)["erase"]
            )

    def test_failure_rolls_back_and_retry_succeeds_then_normal_write(self):
        before = self.state()
        source_before = self.block(before, "B00")
        target_before = self.block(before, "B06")
        self.client.post("/api/fault", json={"enabled": True, "at_page": 3})

        code, failed = self.migrate(20)
        self.assertEqual(code, 409)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["pages_moved"], 0)
        self.assertEqual(failed["attempted"], 2)
        self.assertEqual(failed["source"], "B00")
        self.assertEqual(failed["target"], "B06")
        self.assertEqual(failed["target_spare"], 8)

        mid = self.state()
        b00 = self.block(mid, "B00")
        b04 = self.block(mid, "B06")
        # 原块映射、数据、擦除次数不变；目标块仍为空
        self.assertEqual(b00["erase"], source_before["erase"])
        self.assertEqual(b00["valid"], 6)
        self.assertEqual(b00["pool"], "cold")
        self.assertEqual(b04["erase"], target_before["erase"])
        self.assertEqual(b04["valid"], 0)
        self.assertEqual(b04["free"], 8)
        self.assertEqual(sum(1 for p in b04["pages"] if p["state"] == "staged"), 0)
        for lpn in (1, 2, 3, 4, 5, 6):
            page = self.read(lpn)
            self.assertEqual(page["block"], "B00")

        # 解除故障后重试
        self.client.post("/api/fault", json={"enabled": False, "at_page": 3})
        code, ok = self.migrate(20)
        self.assertEqual(code, 200)
        self.assertEqual(ok["status"], "success")
        self.assertEqual(ok["source"], "B00")
        self.assertEqual(ok["target"], "B06")

        after = self.state()
        self.assertEqual(self.block(after, "B00")["erase"], source_before["erase"] + 1)
        self.assertEqual(self.block(after, "B00")["pool"], "normal")
        self.assertEqual(self.block(after, "B06")["valid"], 6)
        self.assertEqual(self.block(after, "B06")["free"], 2)

        # 后续普通写入应落到刚擦空的低磨损源块 B00（静态均衡的目的）
        written = self.write(301, "迁移后的普通业务数据", cold=False)
        self.assertTrue(written["ok"])
        self.assertEqual(written["block"], "B00")
        page = self.read(301)
        self.assertEqual(page["block"], "B00")
        self.assertEqual(page["content"], "迁移后的普通业务数据")

        # 新冷数据应优先写入高磨损目标块的余页
        cold_write = self.write(302, "新增冷数据", cold=True)
        self.assertEqual(cold_write["block"], "B06")
        self.assertEqual(cold_write["page"], 6)

        # 重试成功后目标块擦除次数不变（未擦除），仅源块 +1
        final = self.state()
        self.assertEqual(self.block(final, "B06")["erase"], target_before["erase"])

    def test_retry_without_failure_is_plain_migration(self):
        self.client.post("/api/fault", json={"enabled": False, "at_page": 2})
        code, result = self.migrate(20)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")

    def test_overwrite_marks_old_page_obsolete_and_appends(self):
        state = self.state()
        old = self.read(1)
        result = self.write(1, "覆盖后的冷数据", cold=True)
        self.assertTrue(result["ok"])
        new = self.read(1)
        self.assertNotEqual((old["block"], old["page"]), (new["block"], new["page"]))
        state_after = self.state()
        block = self.block(state_after, new["block"])
        self.assertEqual(block["pages"][new["page"]]["state"], "valid")
        old_block = self.block(state_after, old["block"])
        self.assertEqual(old_block["pages"][old["page"]]["state"], "obsolete")

    def test_read_missing_and_bad_inputs(self):
        res = self.client.get("/api/read?lpn=999")
        self.assertEqual(res.status_code, 404)
        self.assertFalse(res.get_json()["found"])
        res = self.client.post("/api/write", json={"lpn": "x", "content": "a"})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/write", json={"lpn": 5, "content": "   "})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/migrate", json={"threshold": "abc"})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/fault", json={"enabled": True, "at_page": 0})
        self.assertEqual(res.status_code, 400)

    def test_failed_allocation_keeps_old_mapping(self):
        # 填满普通池的空闲页，直到不存在可擦除（零有效页）的块。
        fills = 0
        lpn = 500
        while True:
            result = self.write(lpn, f"fill-{lpn}")
            if not result["ok"]:
                break
            fills += 1
            lpn += 1
        self.assertGreater(fills, 0)
        before = self.read(lpn - 1)
        blocked = self.write(lpn - 1, "无法分配时应保留旧页", cold=False)
        self.assertFalse(blocked["ok"])
        after = self.read(lpn - 1)
        self.assertEqual((before["block"], before["page"]), (after["block"], after["page"]))
        self.assertEqual(after["content"], before["content"])
        # 池中所有块都还有有效页，确实没有可擦除的车道
        state = self.state()
        self.assertTrue(
            all(b["valid"] > 0 for b in state["blocks"] if b["pool"] == "normal")
        )

    def test_reset_restores_seed(self):
        self.write(1, "x", cold=True)
        self.migrate(20)
        self.client.post("/api/reset")
        state = self.state()
        self.assertEqual(self.block(state, "B00")["erase"], 8)
        self.assertEqual(self.block(state, "B00")["valid"], 6)
        self.assertEqual(state["stats"]["total_moved"], 0)
        self.assertIsNone(state["last_migration"])

    def test_healthz_and_index(self):
        self.assertEqual(self.client.get("/healthz").get_json()["ok"], True)
        html = self.client.get("/").get_data(as_text=True)
        for expected in ("静态磨损均衡演练", "最小擦除次数差", "解除故障并重试"):
            self.assertIn(expected, html)


if __name__ == "__main__":
    unittest.main()
