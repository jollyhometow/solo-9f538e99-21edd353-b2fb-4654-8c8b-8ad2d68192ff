"""静态磨损均衡演练的核心模型（纯内存、单进程）。

模型刻意保持简单：每个块 8 个物理页，页只能顺序追加写；更新逻辑页时
旧物理页变成“无效页”，新数据写到别处。块只有在擦除时才会让擦除次数 +1。

单块擦除上限（erase limit）
---------------------------
每个块都有自己的擦除上限 ``Block.erase_limit``（页面可统一调整，默认
``ERASE_LIMIT_DEFAULT``）。``剩余可擦次数 = max(0, 上限 - 已擦次数)``。

采用的耗尽规则（页面同步说明）：
* 达到上限的块“禁止再擦除”，但其中的有效页仍可读取；
* 耗尽块里的空闲页（``None`` 页，包括一次擦除恰好到上限时擦出的 8 页）
  仍可继续追加写入——即“耗尽块的空页可继续使用”；
* 写入回收与冷数据搬移的候选筛选都要过上限规则：已耗尽候选跳过并继续
  找下一个合格候选；若一次回收会把块擦到上限，先按“擦后规则”判断它能否
  接住这笔写入（本规则下可以，这是该块最后一次擦除）；
* 最终没有合格候选时，写入/搬移整体不生效：旧映射与擦除计数原样保留，
  并返回中文原因。
"""

from __future__ import annotations

import datetime as _dt
import threading
from typing import Any

BLOCK_SIZE = 8

#: 单块擦除上限默认值（演练单位：次）。预置最大擦除次数为 B06 的 62，
#: 取 64 时所有预置块初始均未耗尽，B06 恰好只剩 2 次。
ERASE_LIMIT_DEFAULT = 64
ERASE_LIMIT_MIN = 1
ERASE_LIMIT_MAX = 10000

#: 耗尽块策略。本演练采用 ``keep_free_pages``：耗尽仅禁止擦除，空页继续可写。
POLICY_KEEP_FREE_PAGES = "keep_free_pages"
POLICY_DEACTIVATE = "deactivate"
EXHAUSTED_POLICY_LABELS = {
    POLICY_KEEP_FREE_PAGES: "耗尽块的空闲页继续可写（仅禁止再擦除）",
    POLICY_DEACTIVATE: "耗尽块随块停用（空页也不再写入）",
}

# 预置：4 个低磨损冷数据块（擦除次数、有效页数均不同）；
# 3 个高磨损空块（可接收冷数据）；以及普通数据块/普通空块。
_SEED = [
    # id,   erase, pool,   pages, note
    ("B00", 8, "cold", [1, 2, 3, 4, 5, 6], "低磨损冷数据块"),
    ("B01", 13, "cold", [7, 8, 9], "低磨损冷数据块"),
    ("B02", 16, "cold", [10, 11, 12, 13, 14], "低磨损冷数据块"),
    ("B03", 21, "cold", [15, 16], "低磨损冷数据块"),
    ("B04", 55, "normal", [], "高磨损空块"),
    ("B05", 48, "normal", [], "高磨损空块"),
    ("B06", 62, "normal", [], "高磨损空块"),
    ("B07", 37, "normal", [101, 102, 103, 104], "普通数据块"),
    ("B08", 34, "normal", [], "普通空块"),
    ("B09", 51, "normal", [201, 202, 203, 204, 205], "普通数据块"),
]


class Block:
    def __init__(
        self,
        bid: str,
        erase_count: int,
        pool: str,
        note: str,
        erase_limit: int = ERASE_LIMIT_DEFAULT,
    ):
        self.id = bid
        self.erase_count = erase_count
        self.erase_limit = erase_limit
        self.pool = pool
        self.note = note
        self.pages: list[dict[str, Any] | None] = [None] * BLOCK_SIZE

    def valid_pages(self) -> list[tuple[int, dict[str, Any]]]:
        return [(i, p) for i, p in enumerate(self.pages) if p and p["state"] == "valid"]

    def valid_count(self) -> int:
        return len(self.valid_pages())

    def obsolete_count(self) -> int:
        return sum(1 for p in self.pages if p and p["state"] == "obsolete")

    def free_count(self) -> int:
        return sum(1 for p in self.pages if p is None)

    def is_empty(self) -> bool:
        return all(p is None for p in self.pages)

    # ------------------------------------------------------------ 擦除上限
    def remaining_erases(self) -> int:
        """剩余可擦次数；擦除次数超过上限时钳为 0。"""
        return max(0, self.erase_limit - self.erase_count)

    def is_exhausted(self) -> bool:
        """是否已达到（或超过）单块擦除上限：此后禁止再擦除。"""
        return self.erase_count >= self.erase_limit

    def cap_state(self) -> str:
        if self.is_exhausted():
            return "exhausted"
        if self.remaining_erases() == 1:
            return "last"
        return "ok"


class WearLevelEngine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.fault = {"enabled": False, "at_page": 2}
        # 采用的耗尽规则：耗尽块的空页继续可写，只是不能再擦。
        self.exhausted_policy = POLICY_KEEP_FREE_PAGES
        self.erase_limit = ERASE_LIMIT_DEFAULT
        self.reset()

    # ------------------------------------------------------------------ 初始化
    def reset(self) -> None:
        with self.lock:
            self.blocks: list[Block] = []
            self.events: list[dict[str, Any]] = []
            self.last_migration: dict[str, Any] | None = None
            self.last_threshold = 20
            self.total_moved = 0
            self._write_seq = 0
            self.erase_limit = ERASE_LIMIT_DEFAULT
            self.exhausted_policy = POLICY_KEEP_FREE_PAGES
            self._seed_blocks()
            self._log(
                "系统",
                "info",
                f"演练环境已初始化（10 个块 × 8 页，单块擦除上限 {self.erase_limit} 次；"
                "耗尽块禁止再擦，但其空页仍可写入、有效页仍可读）。",
            )

    def _seed_blocks(self) -> None:
        for bid, erase, pool, lpns, note in _SEED:
            block = Block(bid, erase, pool, note, erase_limit=self.erase_limit)
            for i, lpn in enumerate(lpns):
                cold = pool == "cold"
                block.pages[i] = self._new_page(
                    lpn,
                    (f"冷数据 L{lpn} · 只读归档" if cold else f"普通数据 L{lpn} · 在线业务"),
                    cold,
                )
            self.blocks.append(block)

    def _new_page(self, lpn: int, content: str, cold: bool) -> dict[str, Any]:
        self._write_seq += 1
        return {
            "lpn": lpn,
            "content": content,
            "cold": cold,
            "state": "valid",
            "write_seq": self._write_seq,
        }

    def _block(self, bid: str) -> Block:
        for b in self.blocks:
            if b.id == bid:
                return b
        raise KeyError(bid)

    # ------------------------------------------------------------------ 擦除上限
    def set_erase_limit(self, limit: int) -> dict[str, Any]:
        """统一调整所有块的单块擦除上限（页面“应用上限”按钮调用）。"""
        if isinstance(limit, bool) or not isinstance(limit, int):
            return {"ok": False, "error": "擦除上限必须是整数。"}
        if not ERASE_LIMIT_MIN <= limit <= ERASE_LIMIT_MAX:
            return {
                "ok": False,
                "error": f"擦除上限需在 {ERASE_LIMIT_MIN}–{ERASE_LIMIT_MAX} 次之间。",
            }
        with self.lock:
            self.erase_limit = limit
            for b in self.blocks:
                b.erase_limit = limit
            exhausted = [b.id for b in self.blocks if b.is_exhausted()]
            if exhausted:
                detail = f"当前已耗尽块：{'、'.join(exhausted)}（禁止再擦除；其中有效页仍可读、空闲页仍可写）。"
            else:
                detail = "所有块都还有剩余可擦次数。"
            self._log("擦除上限", "info", f"单块擦除上限已统一设为 {limit} 次/块。{detail}")
            return {"ok": True, "erase_limit": limit, "exhausted": exhausted}

    def cap_blocked_sources(self) -> list[dict[str, Any]]:
        """冷数据池中“有有效页但已耗尽”的搬移源块（搬移提交时需要擦源块）。"""
        with self.lock:
            return [
                {
                    "id": b.id,
                    "erase": b.erase_count,
                    "limit": b.erase_limit,
                    "remaining": b.remaining_erases(),
                    "valid": b.valid_count(),
                }
                for b in self.blocks
                if b.pool == "cold" and b.valid_count() > 0 and b.is_exhausted()
            ]

    # ------------------------------------------------------------------ 查询
    def _logical_pages(self) -> list[dict[str, Any]]:
        result = []
        for b in self.blocks:
            for i, p in enumerate(b.pages):
                if p and p["state"] == "valid":
                    result.append(
                        {
                            "lpn": p["lpn"],
                            "content": p["content"],
                            "cold": p["cold"],
                            "block": b.id,
                            "page": i,
                            "write_seq": p["write_seq"],
                        }
                    )
        result.sort(key=lambda x: x["lpn"])
        return result

    def read(self, lpn: int) -> dict[str, Any] | None:
        with self.lock:
            for b in self.blocks:
                for i, p in enumerate(b.pages):
                    if p and p["state"] == "valid" and p["lpn"] == lpn:
                        return {
                            "found": True,
                            "lpn": lpn,
                            "content": p["content"],
                            "cold": p["cold"],
                            "block": b.id,
                            "page": i,
                            "write_seq": p["write_seq"],
                        }
            return None

    def eligible_pairs(self, threshold: int) -> list[dict[str, Any]]:
        """筛选：低磨损冷数据源块 → 高磨损真空块。

        优先选擦除次数最低的源块，其次选擦除次数最高的目标块。
        擦除上限规则：搬移提交时会擦除源块一次，故源块必须还有至少
        1 次剩余可擦（``erase_count < erase_limit``）；耗尽源块一律剔除，
        候选循环会自然落到后面的合格组合。目标块只被写、不被擦，因此
        耗尽的空块只要空页足够仍可作为目标（其空页继续可用）。
        """
        pairs: list[dict[str, Any]] = []
        sources = [b for b in self.blocks if b.pool == "cold" and b.valid_count() > 0]
        targets = [b for b in self.blocks if b.is_empty()]
        for source in sources:
            need = source.valid_count()
            source_can_erase = source.erase_count < source.erase_limit
            for target in targets:
                diff = target.erase_count - source.erase_count
                if diff < threshold or target.free_count() < need:
                    continue
                if not source_can_erase:
                    # 耗尽源块：不能再擦，不能作为搬移源；继续评估后续组合。
                    continue
                pairs.append(
                    {
                        "source": source,
                        "target": target,
                        "diff": diff,
                        "pages": need,
                    }
                )
        pairs.sort(
            key=lambda p: (
                p["source"].erase_count,
                -p["target"].erase_count,
                p["source"].id,
                p["target"].id,
            )
        )
        return pairs

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            block_rows = []
            for b in self.blocks:
                block_rows.append(
                    {
                        "id": b.id,
                        "erase": b.erase_count,
                        "erase_limit": b.erase_limit,
                        "erase_remaining": b.remaining_erases(),
                        "exhausted": b.is_exhausted(),
                        "cap_state": b.cap_state(),
                        "cap_progress": round(min(1.0, b.erase_count / b.erase_limit), 3)
                        if b.erase_limit
                        else 0.0,
                        "writable_free": b.free_count(),
                        "pool": b.pool,
                        "pool_label": "冷数据池" if b.pool == "cold" else "普通写入池",
                        "note": b.note,
                        "valid": b.valid_count(),
                        "obsolete": b.obsolete_count(),
                        "free": b.free_count(),
                        "empty": b.is_empty(),
                        "pages": [
                            {
                                "index": i,
                                "state": p["state"] if p else "free",
                                "lpn": p["lpn"] if p else None,
                                "content": p["content"] if p else None,
                                "cold": p["cold"] if p else None,
                                "write_seq": p["write_seq"] if p else None,
                            }
                            for i, p in enumerate(b.pages)
                        ],
                    }
                )

            logical = self._logical_pages()
            pairs = self.eligible_pairs(self.last_threshold)
            cold_free = sum(b.free_count() for b in self.blocks if b.pool == "cold")
            stats = {
                "logical_count": len(logical),
                "cold_count": sum(1 for p in logical if p["cold"]),
                "normal_count": sum(1 for p in logical if not p["cold"]),
                "total_erase": sum(b.erase_count for b in self.blocks),
                "cold_free": cold_free,
                "physical_writes": self._write_seq,
                "total_moved": self.total_moved,
                "last_moved": self.last_migration.get("pages_moved")
                if self.last_migration
                else None,
                "erase_limit": self.erase_limit,
                "exhausted_blocks": sum(1 for b in self.blocks if b.is_exhausted()),
                "erase_remaining_total": sum(b.remaining_erases() for b in self.blocks),
                "writable_free_total": sum(b.free_count() for b in self.blocks),
            }
            return {
                "blocks": block_rows,
                "logical_pages": logical,
                "stats": stats,
                "pairs": [
                    {
                        "source_id": p["source"].id,
                        "source_erase": p["source"].erase_count,
                        "source_limit": p["source"].erase_limit,
                        "source_remaining": p["source"].remaining_erases(),
                        "target_id": p["target"].id,
                        "target_erase": p["target"].erase_count,
                        "target_limit": p["target"].erase_limit,
                        "target_remaining": p["target"].remaining_erases(),
                        "diff": p["diff"],
                        "pages": p["pages"],
                    }
                    for p in pairs
                ],
                "fault": dict(self.fault),
                "last_migration": self.last_migration,
                "events": list(reversed(self.events))[:30],
                "threshold": self.last_threshold,
                "block_size": BLOCK_SIZE,
                "erase_limit": self.erase_limit,
                "exhausted_policy": self.exhausted_policy,
                "exhausted_policy_label": EXHAUSTED_POLICY_LABELS[self.exhausted_policy],
            }

    # ------------------------------------------------------------------ 写入
    def _erase(self, block: Block) -> None:
        """擦除块并把擦除计数 +1。调用方必须先通过上限候选判断。"""
        if block.erase_count >= block.erase_limit:
            # 兜底保护：正常候选流程不会对耗尽块调用擦除。
            raise RuntimeError(
                f"{block.id} 已达擦除上限 {block.erase_limit}，禁止再次擦除。"
            )
        block.pages = [None] * BLOCK_SIZE
        block.erase_count += 1

    def _post_erase_accepts_write(self, victim: Block) -> bool:
        """一次擦除（尚未执行）后，按采用的耗尽规则判断该块能否接住本笔写入。

        只有“擦除恰好到上限”的边界候选需要这个判断；擦后仍未耗尽时，
        块内有 8 个空页，恒可接住。
        """
        if victim.erase_count + 1 < victim.erase_limit:
            return True
        # 擦除后将恰好等于上限：按页面声明的规则处理。
        if self.exhausted_policy == POLICY_DEACTIVATE:
            return False  # “随块停用”：擦到上限即停用，本笔不能落该块
        return True  # 本演练采用 keep_free_pages：耗尽块空页继续可用

    def _allocate(self, pool: str) -> dict[str, Any]:
        """在指定池中找一个可写物理页；必要时按擦除上限回收零有效页块。

        返回成功字典 ``{block, page, erased, erase_before, erase_after,
        cap_reached}``；失败返回 ``{"error": 中文原因}``，且不产生任何
        擦除或映射变更。
        """
        pool_label = "冷数据池" if pool == "cold" else "普通写入池"
        holders = [b for b in self.blocks if b.pool == pool]
        # 冷数据尽量放到高磨损块；普通数据使用低磨损块（这正是静态均衡腾挪的目的）。
        if pool == "cold":
            holders.sort(key=lambda b: (-b.erase_count, b.id))
        else:
            holders.sort(key=lambda b: (b.erase_count, b.id))

        # 1) 已有 None 空页：顺序追加。耗尽块的空页在当前采用的规则下同样可用。
        for b in holders:
            for i, p in enumerate(b.pages):
                if p is None:
                    return {
                        "block": b,
                        "page": i,
                        "erased": False,
                        "erase_before": b.erase_count,
                        "erase_after": b.erase_count,
                        "cap_reached": b.is_exhausted(),
                    }

        # 2) 没有空页：只能擦除“没有有效页”的同池块（其内容都已失效）。
        reclaim = [b for b in holders if b.valid_count() == 0]
        reclaim.sort(key=lambda b: (b.erase_count, b.id))
        skipped: list[str] = []
        for victim in reclaim:
            # 候选不可用情形 A：已经耗尽，不能再擦。
            if victim.erase_count >= victim.erase_limit:
                reason = (
                    f"{victim.id}（擦除 {victim.erase_count}/{victim.erase_limit}，"
                    "已耗尽，禁止再擦）"
                )
                skipped.append(reason)
                self._log(
                    "垃圾回收",
                    "warning",
                    f"回收候选 {reason}，当前候选不可用；跳过并继续寻找下一个合格块。",
                )
                continue
            # 候选不可用情形 B：这一擦会到上限，按“擦后规则”判断能否接写入。
            if not self._post_erase_accepts_write(victim):
                reason = (
                    f"{victim.id}（再擦一次将达上限 {victim.erase_limit}，"
                    "按“随块停用”规则擦后不可写入）"
                )
                skipped.append(reason)
                self._log(
                    "垃圾回收",
                    "warning",
                    f"回收候选 {reason}，当前候选不可用；跳过并继续寻找下一个合格块。",
                )
                continue

            erase_before = victim.erase_count
            self._erase(victim)
            cap_reached = victim.is_exhausted()
            if cap_reached:
                cap_note = (
                    f"，擦除 {erase_before}→{victim.erase_count} 恰好达到单块上限 "
                    f"{victim.erase_limit}（最后一次擦除）；按当前规则该块停用擦除、"
                    "但擦出的 8 个空页仍可继续写入"
                )
                level = "warning"
            else:
                cap_note = (
                    f"（擦除次数 {erase_before}→{victim.erase_count}，"
                    f"上限 {victim.erase_limit}，剩余可擦 {victim.remaining_erases()}）"
                )
                level = "info"
            self._log("垃圾回收", level, f"{victim.id} 已无有效页，擦除后回收{cap_note}。")
            for i, p in enumerate(victim.pages):
                if p is None:
                    return {
                        "block": victim,
                        "page": i,
                        "erased": True,
                        "erase_before": erase_before,
                        "erase_after": victim.erase_count,
                        "cap_reached": cap_reached,
                    }

        # 3) 所有候选都不可用：不擦任何块，交由 write 保留原映射与计数。
        if not reclaim:
            error = (
                f"{pool_label}的 {len(holders)} 个块均已写满且都仍含有效页，"
                "没有零有效页的可回收块；请先执行冷数据搬移、调整擦除上限或重置演练。"
            )
        else:
            error = (
                f"{pool_label}没有可接住本笔写入的合格回收块；候选评估后全部不可用："
                f"{'；'.join(skipped)}。当前写入未执行，原映射与擦除计数保持不变。"
                "请提高单块擦除上限、先搬移/回收其他块或重置演练。"
            )
        return {"error": error}

    def write(self, lpn: int, content: str, cold: bool) -> dict[str, Any]:
        with self.lock:
            content = content.strip()
            if not content:
                return {"ok": False, "error": "内容不能为空。"}
            if len(content) > 120:
                return {"ok": False, "error": "内容过长（最多 120 个字符）。"}

            old = self.read(lpn)
            # 先确保新位置可用，避免分配失败时把旧映射提前作废。
            allocated = self._allocate("cold" if cold else "normal")
            if "error" in allocated:
                return {"ok": False, "error": allocated["error"]}
            if old:
                source = self._block(old["block"])
                source.pages[old["page"]]["state"] = "obsolete"
            block, page_idx = allocated["block"], allocated["page"]
            block.pages[page_idx] = self._new_page(lpn, content, cold)

            result = {
                "ok": True,
                "lpn": lpn,
                "cold": cold,
                "block": block.id,
                "page": page_idx,
                "write_seq": block.pages[page_idx]["write_seq"],
                "overwrote": old,
                "reclaimed": allocated["erased"],
                "cap_reached": allocated["cap_reached"],
                "erase_limit": block.erase_limit,
                "block_erase_before": allocated["erase_before"],
                "block_erase": block.erase_count,
                "erase_remaining": block.remaining_erases(),
            }
            if old:
                detail = (
                    f"L{lpn} 覆盖写入（{ '冷数据' if cold else '普通数据' }）→ "
                    f"{block.id}/p{page_idx}；旧页 {old['block']}/p{old['page']} 标记为无效。"
                )
            else:
                detail = (
                    f"L{lpn} 新写入（{ '冷数据' if cold else '普通数据' }）→ "
                    f"{block.id}/p{page_idx}。"
                )
            if allocated["erased"]:
                detail += (
                    f" 本次写入触发回收擦除 {block.id}："
                    f"{allocated['erase_before']}→{block.erase_count}"
                    f"（上限 {block.erase_limit}，剩余可擦 {block.remaining_erases()}）。"
                )
            self._log("逻辑写入", "success", detail)
            return result

    # ------------------------------------------------------------------ 故障注入
    def set_fault(self, enabled: bool, at_page: int) -> dict[str, Any]:
        with self.lock:
            if not 1 <= at_page <= BLOCK_SIZE:
                return {"ok": False, "error": f"故障页序号必须在 1–{BLOCK_SIZE} 之间。"}
            changed = self.fault["enabled"] != enabled or self.fault["at_page"] != at_page
            self.fault = {"enabled": enabled, "at_page": at_page}
            if enabled:
                self._log(
                    "故障注入",
                    "warning",
                    f"故障已启用：搬移进行到第 {at_page} 页时模拟失败；映射/数据将回滚。",
                )
            elif changed:
                self._log("故障注入", "info", "故障已解除，可重试冷数据搬移。")
            return {"ok": True, "fault": dict(self.fault)}

    # ------------------------------------------------------------------ 搬移
    def migrate(self, threshold: int) -> dict[str, Any]:
        """执行一次“搬齐 → 切换映射 → 擦空源块”的原子操作。

        失败时把暂存页全部丢弃；源块映射、数据、擦除次数、目标块状态均不变。
        """
        with self.lock:
            self.last_threshold = threshold
            pairs = self.eligible_pairs(threshold)
            cap_blocked = self.cap_blocked_sources()
            if not pairs:
                if cap_blocked:
                    blocked_desc = "、".join(
                        f"{x['id']}（擦除 {x['erase']}/{x['limit']}，剩余可擦 0，"
                        f"仍有 {x['valid']} 个有效页可读）"
                        for x in cap_blocked
                    )
                    message = (
                        f"没有可执行的搬移组合：冷数据源块 {blocked_desc} 已达到单块擦除上限，"
                        f"而搬移提交时必须擦除源块一次，按规则不能再擦；其余源/目标组合也不满足"
                        f"“擦除次数差 ≥ {threshold}”或目标空页要求。本次搬移未执行，"
                        "原逻辑映射与所有块的擦除计数保持不变。可提高擦除上限或重置演练后重试。"
                    )
                else:
                    message = (
                        f"没有满足“擦除次数差 ≥ {threshold}”的源块/空块组合"
                        "（或目标空闲页不足以容纳源块有效页）。本次搬移未执行，"
                        "原逻辑映射与擦除计数保持不变。"
                    )
                result = {
                    "ok": False,
                    "status": "none",
                    "message": message,
                    "pages_moved": 0,
                    "threshold": threshold,
                    "cap_blocked_sources": cap_blocked,
                    "erase_limit": self.erase_limit,
                }
                self.last_migration = result
                self._log("冷数据搬移", "warning", message)
                return result

            pair = pairs[0]
            source: Block = pair["source"]
            target: Block = pair["target"]
            if cap_blocked:
                skipped_desc = "、".join(x["id"] for x in cap_blocked)
                self._log(
                    "擦除上限",
                    "warning",
                    f"搬移候选中的耗尽源块 {skipped_desc} 不能再擦，已跳过并继续寻找；"
                    f"本次改选 {source.id} → {target.id}（阈值 {threshold}）。",
                )
            valid = source.valid_pages()
            fault_enabled = self.fault["enabled"]
            fault_at = min(self.fault["at_page"], len(valid))
            staged: list[int] = []
            moves: list[dict[str, Any]] = []

            for seq, (source_page, page) in enumerate(valid, start=1):
                if fault_enabled and seq == fault_at:
                    # 回滚：暂存页只是演练数据，全部丢弃，目标块恢复为空。
                    for target_page in staged:
                        target.pages[target_page] = None
                    result = {
                        "ok": False,
                        "status": "failed",
                        "message": (
                            f"第 {fault_at} 页搬移失败，已回滚 {len(staged)} 页暂存写入；"
                            "原逻辑映射与数据保持不变。解除故障后可重试。"
                        ),
                        "pages_moved": 0,
                        "attempted": len(staged),
                        "fail_page": fault_at,
                        "threshold": threshold,
                        "source": source.id,
                        "source_erase_before": source.erase_count,
                        "source_erase_after": source.erase_count,
                        "source_erase_limit": source.erase_limit,
                        "source_remaining": source.remaining_erases(),
                        "target": target.id,
                        "target_erase": target.erase_count,
                        "target_spare": target.free_count(),
                        "cap_blocked_sources": cap_blocked,
                        "fault": True,
                    }
                    self.last_migration = result
                    self._log("冷数据搬移", "error", result["message"])
                    return result

                free_page = next(i for i, p in enumerate(target.pages) if p is None)
                target.pages[free_page] = {
                    "lpn": page["lpn"],
                    "content": page["content"],
                    "cold": page["cold"],
                    "state": "staged",
                    "write_seq": 0,
                }
                staged.append(free_page)
                moves.append(
                    {
                        "lpn": page["lpn"],
                        "from_page": source_page,
                        "to_page": free_page,
                    }
                )

            # 全部搬齐后才提交：先建立新映射，再擦空源块。
            for target_page in staged:
                target.pages[target_page]["state"] = "valid"
                target.pages[target_page]["write_seq"] = self._new_write_seq()
            erase_before = source.erase_count
            self._erase(source)
            source_cap_reached = source.is_exhausted()
            source.pool = "normal"
            target.pool = "cold"

            cap_note = ""
            if source_cap_reached:
                cap_note = (
                    f"源块这次擦除恰好达到上限 {source.erase_limit}（剩余可擦 0）；"
                    "此后它不会再被擦除，但其空页仍可继续承接普通写入。"
                )
            result = {
                "ok": True,
                "status": "success",
                "message": (
                    f"{source.id} 的 {len(moves)} 个有效页已搬到 {target.id}，"
                    f"映射已切换；源块擦空（擦除 {erase_before}→{source.erase_count}，"
                    f"上限 {source.erase_limit}，剩余可擦 {source.remaining_erases()}），"
                    f"转入普通写入池；目标余页 {target.free_count()} 页保留给冷数据。{cap_note}"
                ),
                "pages_moved": len(moves),
                "attempted": len(moves),
                "fail_page": None,
                "threshold": threshold,
                "source": source.id,
                "source_erase_before": erase_before,
                "source_erase_after": source.erase_count,
                "source_erase_limit": source.erase_limit,
                "source_remaining_after": source.remaining_erases(),
                "source_cap_reached": source_cap_reached,
                "target": target.id,
                "target_erase": target.erase_count,
                "target_spare": target.free_count(),
                "cap_blocked_sources": cap_blocked,
                "exhausted_policy": self.exhausted_policy,
                "fault": False,
                "moves": moves,
            }
            self.last_migration = result
            self.total_moved += len(moves)
            self._log("冷数据搬移", "success", result["message"])
            return result

    def _new_write_seq(self) -> int:
        self._write_seq += 1
        return self._write_seq

    # ------------------------------------------------------------------ 日志
    def _log(self, action: str, level: str, detail: str) -> None:
        self.events.append(
            {
                "time": _dt.datetime.now().strftime("%H:%M:%S"),
                "action": action,
                "level": level,
                "detail": detail,
            }
        )
