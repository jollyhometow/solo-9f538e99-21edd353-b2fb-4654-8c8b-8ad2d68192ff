"""静态磨损均衡演练的核心模型（纯内存、单进程）。

模型刻意保持简单：每个块 8 个物理页，页只能顺序追加写；更新逻辑页时
旧物理页变成“无效页”，新数据写到别处。块只有在擦除时才会让擦除次数 +1。
"""

from __future__ import annotations

import datetime as _dt
import threading
from typing import Any

BLOCK_SIZE = 8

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
    def __init__(self, bid: str, erase_count: int, pool: str, note: str):
        self.id = bid
        self.erase_count = erase_count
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


class WearLevelEngine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.fault = {"enabled": False, "at_page": 2}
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
            self._seed_blocks()
            self._log("系统", "info", "演练环境已初始化（10 个块 × 8 页）。")

    def _seed_blocks(self) -> None:
        for bid, erase, pool, lpns, note in _SEED:
            block = Block(bid, erase, pool, note)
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
        """
        pairs: list[dict[str, Any]] = []
        sources = [b for b in self.blocks if b.pool == "cold" and b.valid_count() > 0]
        targets = [b for b in self.blocks if b.is_empty()]
        for source in sources:
            need = source.valid_count()
            for target in targets:
                diff = target.erase_count - source.erase_count
                if diff < threshold or target.free_count() < need:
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
                "last_moved": self.last_migration["pages_moved"]
                if self.last_migration
                else None,
            }
            return {
                "blocks": block_rows,
                "logical_pages": logical,
                "stats": stats,
                "pairs": [
                    {
                        "source_id": p["source"].id,
                        "source_erase": p["source"].erase_count,
                        "target_id": p["target"].id,
                        "target_erase": p["target"].erase_count,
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
            }

    # ------------------------------------------------------------------ 写入
    def _allocate(self, pool: str) -> tuple[Block, int] | None:
        """在指定池中找一个空闲物理页；必要时擦除零有效页块。"""
        holders = [b for b in self.blocks if b.pool == pool]
        # 冷数据尽量放到高磨损块；普通数据使用低磨损块（这正是静态均衡腾挪的目的）。
        if pool == "cold":
            holders.sort(key=lambda b: (-b.erase_count, b.id))
        else:
            holders.sort(key=lambda b: (b.erase_count, b.id))
        for b in holders:
            for i, p in enumerate(b.pages):
                if p is None:
                    return b, i
        # 没有空页：只能擦除“没有有效页”的同池块（其内容都已失效）。
        reclaim = [b for b in holders if b.valid_count() == 0]
        if reclaim:
            victim = sorted(reclaim, key=lambda b: (b.erase_count, b.id))[0]
            self._erase(victim)
            self._log(
                "垃圾回收",
                "info",
                f"{victim.id} 已无有效页，擦除后回收（擦除次数 {victim.erase_count - 1}→{victim.erase_count}）。",
            )
            for i, p in enumerate(victim.pages):
                if p is None:
                    return victim, i
        return None

    def _erase(self, block: Block) -> None:
        block.pages = [None] * BLOCK_SIZE
        block.erase_count += 1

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
            if not allocated:
                where = "冷数据池" if cold else "普通写入池"
                return {
                    "ok": False,
                    "error": f"{where}没有可用空页；请先执行冷数据搬移/重置演练。",
                }
            if old:
                source = self._block(old["block"])
                source.pages[old["page"]]["state"] = "obsolete"
            block, page_idx = allocated
            block.pages[page_idx] = self._new_page(lpn, content, cold)

            result = {
                "ok": True,
                "lpn": lpn,
                "cold": cold,
                "block": block.id,
                "page": page_idx,
                "write_seq": block.pages[page_idx]["write_seq"],
                "overwrote": old,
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
            if not pairs:
                return {
                    "ok": False,
                    "status": "none",
                    "message": f"没有满足“擦除次数差 ≥ {threshold}”的源块/空块组合。",
                }

            pair = pairs[0]
            source: Block = pair["source"]
            target: Block = pair["target"]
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
                        "target": target.id,
                        "target_erase": target.erase_count,
                        "target_spare": target.free_count(),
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
            source.pool = "normal"
            target.pool = "cold"

            result = {
                "ok": True,
                "status": "success",
                "message": (
                    f"{source.id} 的 {len(moves)} 个有效页已搬到 {target.id}，"
                    f"映射已切换；源块擦空（擦除 {erase_before}→{source.erase_count}），"
                    f"转入普通写入池；目标余页 {target.free_count()} 页保留给冷数据。"
                ),
                "pages_moved": len(moves),
                "attempted": len(moves),
                "fail_page": None,
                "threshold": threshold,
                "source": source.id,
                "source_erase_before": erase_before,
                "source_erase_after": source.erase_count,
                "target": target.id,
                "target_erase": target.erase_count,
                "target_spare": target.free_count(),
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
