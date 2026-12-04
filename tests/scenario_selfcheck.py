#!/usr/bin/env python3
"""交付前规定的三个场景自测（可读转录版，直接驱动内存模型）。

运行：
    python3 tests/scenario_selfcheck.py

退出码 0 表示三个场景的断言全部通过。接口级回归见
``python3 -m unittest discover -s tests -v``（含 test_erase_limit.py）。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wearlevel import BLOCK_SIZE, WearLevelEngine  # noqa: E402


def occupy(block, seq_start: int, state: str = "valid") -> None:
    for i in range(BLOCK_SIZE):
        page = eng._new_page(seq_start + i, f"布景 {block.id}-{i}", cold=False)
        page["state"] = state
        block.pages[i] = page


def row(eng: WearLevelEngine, bid: str) -> str:
    b = eng._block(bid)
    return (
        f"{b.id}: 擦除 {b.erase_count}/{b.erase_limit} "
        f"剩余可擦 {b.remaining_erases()} 可写空页 {b.free_count()} "
        f"有效 {b.valid_count()} 无效 {b.obsolete_count()} 池={b.pool}"
    )


results: list[tuple[str, bool, str]] = []


def check(scene: str, name: str, ok: bool, detail: str = "") -> None:
    results.append((scene, name, ok))
    print(f"    [{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else ""))


def main() -> int:
    global eng
    eng = WearLevelEngine()

    # ============================================================ 场景 1
    print("\n=== 场景 1：只剩最后一次擦除时的写入结果 ===")
    eng.reset()
    eng.set_erase_limit(10)
    print("  统一上限设为 10；把普通写入池 6 个块布景为 8 页全占满：")
    for n, bid in enumerate(("B04", "B05", "B06", "B07", "B08", "B09")):
        occupy(eng._block(bid), 9000 + n * 100, "valid")
    victim = eng._block("B08")
    victim.erase_count = 9          # 9/10，恰好剩最后一次擦除
    for p in victim.pages:
        p["state"] = "obsolete"     # 零有效页 → 回收候选
    print("  布景后候选 B08：" + row(eng, "B08"))

    r1 = eng.write(8001, "最后一次擦除后的写入", cold=False)
    print(f"  写入 L8001 → ok={r1['ok']} 落点={r1.get('block')}/p{r1.get('page')} "
          f"回收擦除={r1.get('reclaimed')} 到上限={r1.get('cap_reached')} "
          f"擦除 {r1.get('block_erase_before')}→{r1.get('block_erase')} "
          f"剩余 {r1.get('erase_remaining')}")
    check("场景1", "写入成功并落入被最后一次擦除的 B08/p0",
          r1["ok"] and r1["block"] == "B08" and r1["page"] == 0)
    check("场景1", "回收把 B08 从 9 擦到上限 10，剩余可擦 0",
          r1["block_erase"] == 10 and r1["erase_remaining"] == 0 and r1["cap_reached"])
    check("场景1", "B08 状态为耗尽、可写空页 7（擦出 8 页占用 1）",
          eng._block("B08").is_exhausted() and eng._block("B08").free_count() == 7)

    r1b = eng.write(8002, "耗尽块空页继续使用", cold=False)
    print(f"  再写 L8002 → {r1b.get('block')}/p{r1b.get('page')} "
          f"触发擦除={r1b.get('reclaimed')}；B08 擦除次数仍为 {eng._block('B08').erase_count}")
    check("场景1", "耗尽块的空闲页可继续追加（B08/p1，不再擦除）",
          r1b["ok"] and r1b["block"] == "B08" and r1b["page"] == 1
          and not r1b["reclaimed"] and eng._block("B08").erase_count == 10)

    # ============================================================ 场景 2
    print("\n=== 场景 2：当前候选不可用，另一块仍能回收 ===")
    eng.reset()  # 上限恢复默认 64
    for n, bid in enumerate(("B04", "B05", "B06", "B07", "B08", "B09")):
        occupy(eng._block(bid), 9000 + n * 100, "valid")
    a = eng._block("B08")
    a.erase_count, a.erase_limit = 10, 10   # 回收排序最前 (erase=10) 但已耗尽
    for p in a.pages:
        p["state"] = "obsolete"
    b = eng._block("B07")
    b.erase_count, b.erase_limit = 37, 64   # 另一个零有效页候选，仍有 27 次余量
    for p in b.pages:
        p["state"] = "obsolete"
    print("  候选 A（排序最前）：" + row(eng, "B08"))
    print("  候选 B（备选）    ：" + row(eng, "B07"))

    r2 = eng.write(9001, "跳过 B08 后回收 B07", cold=False)
    print(f"  写入 L9001 → ok={r2['ok']} 落点={r2.get('block')}/p{r2.get('page')} "
          f"擦除 {r2.get('block_erase_before')}→{r2.get('block_erase')}")
    print("  回收后 B08：" + row(eng, "B08"))
    print("  回收后 B07：" + row(eng, "B07"))
    check("场景2", "首选耗尽候选 B08 被跳过，写入经 B07 回收成功",
          r2["ok"] and r2["block"] == "B07" and r2["block_erase"] == 38)
    check("场景2", "B08 未被擦除（计数保持 10，8 个 obsolete 页保留）",
          eng._block("B08").erase_count == 10
          and eng._block("B08").obsolete_count() == 8)
    check("场景2", "事件日志记录了跳过并继续寻找",
          any("B08" in e["detail"] and "继续寻找" in e["detail"] for e in eng.events))

    # ============================================================ 场景 3
    print("\n=== 场景 3：冷数据搬移遇到耗尽源块 ===")
    print("\n  -- 3a：统一上限 8，首选源 B00(8/8) 耗尽且所有冷源均耗尽 --")
    eng.reset()
    eng.set_erase_limit(8)
    print("  搬移前 B00：" + row(eng, "B00") + f"；L1..L6 位置示例 L1={eng.read(1)['block']}/p{eng.read(1)['page']}")
    m3a = eng.migrate(20)
    print(f"  migrate(20) → ok={m3a['ok']} status={m3a['status']}")
    print(f"  原因：{m3a['message']}")
    print("  搬移后 B00：" + row(eng, "B00"))
    check("场景3a", "返回 none 并明确告知耗尽源块与上限原因",
          (not m3a["ok"]) and m3a["status"] == "none" and "B00" in m3a["message"] and "上限" in m3a["message"])
    check("场景3a", "B00 映射/数据/擦除计数/池归属原样保留（8 次、6 有效、cold）",
          eng._block("B00").erase_count == 8 and eng._block("B00").valid_count() == 6
          and eng._block("B00").pool == "cold" and eng.read(1)["block"] == "B00"
          and eng.read(6)["block"] == "B00")
    check("场景3a", "目标 B06 仍为空、擦除次数不变（62）",
          eng._block("B06").is_empty() and eng._block("B06").erase_count == 62)

    print("\n  -- 3b：仅 B00 自身上限 8（耗尽），其余块上限 64 → 跳过 B00 改选 B01→B06 --")
    eng.reset()
    eng._block("B00").erase_limit = 8
    m3b = eng.migrate(20)
    print(f"  migrate(20) → ok={m3b['ok']} source={m3b.get('source')} target={m3b.get('target')} "
          f"擦除 {m3b.get('source_erase_before')}→{m3b.get('source_erase_after')} "
          f"跳过耗尽源={[x['id'] for x in m3b.get('cap_blocked_sources', [])]}")
    print(f"  结果说明：{m3b['message']}")
    print("  搬移后 B00：" + row(eng, "B00"))
    print("  搬移后 B01：" + row(eng, "B01"))
    print("  搬移后 B06：" + row(eng, "B06"))
    check("场景3b", "B00 耗尽被剔除后，合格首选 B01→B06 搬移成功",
          m3b["ok"] and m3b["source"] == "B01" and m3b["target"] == "B06"
          and m3b["source_erase_after"] == 14)
    check("场景3b", "耗尽的 B00 未被擦，L1..L6 仍映射在 B00 且可读",
          eng._block("B00").erase_count == 8 and eng._block("B00").valid_count() == 6
          and all(eng.read(lpn)["block"] == "B00" for lpn in range(1, 7)))
    check("场景3b", "L7..L9 已随 B01 搬到 B06",
          all(eng.read(lpn)["block"] == "B06" for lpn in (7, 8, 9))
          and eng._block("B06").valid_count() == 3)

    # ============================================================ 汇总
    total = len(results)
    passed = sum(1 for _, _, ok in results if ok)
    print(f"\n=== 汇总：{passed}/{total} 项断言通过 ===")
    for scene, name, ok in results:
        if not ok:
            print(f"  未通过：[{scene}] {name}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
