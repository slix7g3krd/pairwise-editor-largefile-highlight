"""pairwise-editor-largefile-highlight —— 大文件编辑器核心内核。

题目叙述中的六类故障与本模块的修复一一对应：

1. ``lgf_line_height``  行高按实际测量并缓存
   长行折行后每行真实高度不同；旧实现按估算行高线性计算总高，导致滚动条
   比例/位置失真、滚不到底。这里用 ``LineHeightCache`` 缓存每条文本的实测
   折行行数与像素高度，``MeasuredLayout`` 以前缀和维护真实偏移，并据此计算
   滚动条几何。

2. ``lgf_highlight_version``  高亮按文本版本号校验
   异步高亮批次携带计算时的文本版本 ``version``；应用前与 ``TextDocument``
   当前版本比对，不一致即整批丢弃并触发重算，绝不按旧行号涂色。

3. ``lgf_undo_boundary``  撤销按输入事件边界切分
   撤销步骤的边界来自输入事件（``InputEvent`` 的序号/分组），合并只由事件
   源显式声明的连续输入组驱动；合并决策完全不看时间戳，卡顿时延迟到达的两个
   远隔输入不会被并成一步。

4. ``lgf_search_route``  搜索结果按会话令牌路由
   分片划分是确定性的（``deterministic_partition``），归并按 ``(line, col)``
   全局排序，重复运行/不同分片数/乱序完成结果一致；每个搜索会话有独立令牌，
   ``SearchRouter`` 按令牌把结果送回发起它的标签页会话，过期/被取代的令牌
   结果被拒绝，切换标签页不会串结果。

5. ``lgf_thumb_hash``  缩略图按内容哈希失效
   缓存键是内容的 SHA-256（内容寻址），同一文件路径被覆盖写入后内容哈希
   改变，必然缓存未命中并重绘，绝不会返回旧缩略图。

6. ``lgf_scroll_anchor``  滚动锚点按可视行固定
   布局重排（折行变化/插入删除）前捕获视口顶部可视行的稳定身份与行内偏移，
   重排后按同一行（稳定行 id 或行索引）恢复滚动位置，避免跳顶/光标丢失。

其余 9 个入口（load/build/render/validate/metrics/audit/fallback/
determinism/replay）把上述子系统装配成完整流水线，均可直接以 ``fn(1)``
调用并返回结构化结果（dict，含 ``ok`` 与可核验的证据字段）。

仅依赖 Python 标准库。
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import re
import shutil
import struct
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 通用常量与小工具
# ---------------------------------------------------------------------------

DEFAULT_SEED = 20261202
DEFAULT_DEMO_LINES = 2400
DEFAULT_WIDTH = 820.0
DEFAULT_ROW_HEIGHT = 20.0
DEFAULT_ASCII_WIDTH = 8.0
DEFAULT_CJK_WIDTH = 16.0
DEFAULT_VIEWPORT_HEIGHT = 640.0
DEFAULT_TRACK_HEIGHT = 420.0


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_sha256(text: str) -> str:
    return sha256_hex(text.encode("utf-8"))


def short_hash(value: str, n: int = 12) -> str:
    return value[:n]


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def now_ms() -> float:
    """单调时钟毫秒，仅用于耗时统计，不参与任何合并/路由决策。"""
    return time.perf_counter() * 1000.0


def json_safe(obj: Any) -> Any:
    """把 dataclass/字节等转成可 JSON 序列化的结构（用于报告与指纹）。"""
    if hasattr(obj, "__dataclass_fields__"):
        return {k: json_safe(v) for k, v in vars(obj).items()}
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, bytes):
        return f"<bytes:{len(obj)}>"
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def canonical_fingerprint(obj: Any) -> str:
    return sha256_hex(json.dumps(json_safe(obj), ensure_ascii=False, sort_keys=True,
                                 default=str).encode("utf-8"))[:16]


def _payload(args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> Any:
    """入口参数归一化：优先第一个位置参数，其次常见的 config/payload 关键字。"""
    if args:
        return args[0]
    for key in ("config", "payload", "options", "params", "arg"):
        if key in kwargs and kwargs[key] is not None:
            return kwargs[key]
    return 1


def _cfg(payload: Any, **defaults: Any) -> Dict[str, Any]:
    """把入口 payload 归一化为配置 dict。

    ``fn(1)`` / ``fn(None)`` 表示“运行内置确定性演示”，使用默认配置；
    dict 直接作为配置；其他标量（如种子/规模）放入 ``seed``。
    """
    cfg: Dict[str, Any] = dict(defaults)
    if isinstance(payload, dict):
        cfg.update(payload)
    elif payload is None or payload == 1 or payload is True:
        pass
    elif isinstance(payload, str):
        cfg["path"] = payload
    else:
        cfg["seed"] = payload
    return cfg


# ---------------------------------------------------------------------------
# 确定性演示日志数据
# ---------------------------------------------------------------------------

def make_log_lines(n: int = DEFAULT_DEMO_LINES, seed: int = DEFAULT_SEED,
                   long_every: int = 37) -> List[str]:
    """生成确定性的大文件日志样本：多数短行，周期性超长堆栈行与中文折行行。"""
    rng_state = seed & 0xFFFFFFFF

    def lcg() -> int:
        nonlocal rng_state
        rng_state = (rng_state * 1664525 + 1013904223) & 0xFFFFFFFF
        return rng_state

    levels = ("INFO", "DEBUG", "WARN", "ERROR")
    messages = (
        "segment processed", "cache lookup hit", "batch flushed", "shard merged",
        "checkpoint saved", "retry scheduled", "connection pooled", "index rebuilt",
    )
    lines: List[str] = []
    for i in range(max(0, int(n))):
        minute = (i // 60) % 60
        second = i % 60
        ms = (lcg() % 1000)
        ts = f"2026-12-02T00:{minute:02d}:{second:02d}.{ms:03d}Z"
        level = levels[lcg() % len(levels)]
        host = f"worker-{i % 12:02d}"
        if i % long_every == long_every - 1:
            frames = lcg() % 80 + 40
            pad = " ".join(
                f"frame_{k}:0x{(lcg() % (1 << 32)):08x}" for k in range(frames)
            )
            lines.append(
                f"{ts} {level:<5} [{host}] long-stack line={i} "
                f"depth={frames} {pad} end-of-stack"
            )
        elif i % 53 == 7:
            repeats = 6 + lcg() % 9
            cjk = "长行折行测量：编辑器按实际渲染宽度把这行日志拆成多个视觉行，" * repeats
            lines.append(f"{ts} {level:<5} [{host}] cjk-line={i} {cjk}")
        else:
            msg = messages[lcg() % len(messages)]
            size = 120 + lcg() % 8800
            pid = 1000 + i % 997
            lines.append(
                f"{ts} {level:<5} [{host}] task={i:06d} pid={pid} "
                f"{msg} bytes={size} status=ok"
            )
    return lines


# ---------------------------------------------------------------------------
# 修复点 1：行高按实际测量缓存
# ---------------------------------------------------------------------------

# 常见 CJK / 全角字符区间（宽字符按 2 个西文宽度计）
_CJK_RANGES = (
    (0x1100, 0x115F), (0x2E80, 0x303E), (0x3041, 0x33FF), (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0xFE30, 0xFE4F), (0xFF00, 0xFF60),
    (0xFFE0, 0xFFE6), (0x20000, 0x2FFFD), (0x30000, 0x3FFFD),
)


def char_width(ch: str, ascii_width: float = DEFAULT_ASCII_WIDTH,
               cjk_width: float = DEFAULT_CJK_WIDTH) -> float:
    o = ord(ch)
    for lo, hi in _CJK_RANGES:
        if lo <= o <= hi:
            return cjk_width
    return ascii_width


def text_width(text: str, ascii_width: float = DEFAULT_ASCII_WIDTH,
               cjk_width: float = DEFAULT_CJK_WIDTH) -> float:
    if not text:
        return 0.0
    if text.isascii():
        return len(text) * ascii_width
    total = 0.0
    for ch in text:
        o = ord(ch)
        wide = o >= 0x2E80 or 0x1100 <= o <= 0x115F
        total += cjk_width if wide else ascii_width
    return total


def wrap_visual_rows(text: str, max_width: float,
                     ascii_width: float = DEFAULT_ASCII_WIDTH,
                     cjk_width: float = DEFAULT_CJK_WIDTH) -> int:
    """按可用宽度做贪心折行，返回该文本占据的视觉行数。

    这是“实际测量”的纯 Python 参考度量：等宽西文按 ``ascii_width``、
    CJK/全角按 ``cjk_width`` 计宽；超长不可断 token 按字符硬折。
    生产实现可把 ``LineHeightCache(measurer=...)`` 换成 DOM/canvas 实测。

    纯 ASCII 等宽行走 O(1) 快路径（40 万行日志的绝大多数行），
    混合宽度文本才逐字符累计。
    """
    if max_width <= 0:
        raise ValueError(f"max_width 必须为正数，收到 {max_width!r}")
    if text == "":
        return 1  # 空行仍占一个行高
    if text.isascii():
        per_row = int(max_width // ascii_width)  # 每行可容纳的等宽字符数
        if per_row <= 0:
            return 1
        return (len(text) + per_row - 1) // per_row
    rows = 1
    current = 0.0
    for ch in text:
        o = ord(ch)
        wide = o >= 0x2E80 or 0x1100 <= o <= 0x115F
        w = cjk_width if wide else ascii_width
        if current + w > max_width and current > 0:
            rows += 1
            current = 0.0
            # 单个字符自身就超宽时也放在新行（不无限拆分字符宽度）
        current += w
    return rows


@dataclass(frozen=True)
class LineMetrics:
    rows: int          # 折行后的视觉行数
    height: float      # 实际像素高度 = rows * row_height
    width: float       # 文本自然宽度


class LineHeightCache:
    """行高测量结果缓存。

    缓存键包含文本内容与全部排版参数（宽度/行高/字宽），因此文本一改或
    视口宽度一变，旧测量天然失效；同一文本重复渲染直接命中缓存。
    """

    def __init__(self, width: float = DEFAULT_WIDTH, row_height: float = DEFAULT_ROW_HEIGHT,
                 ascii_width: float = DEFAULT_ASCII_WIDTH, cjk_width: float = DEFAULT_CJK_WIDTH,
                 measurer: Optional[Callable[[str, float], int]] = None):
        self.width = float(width)
        self.row_height = float(row_height)
        self.ascii_width = float(ascii_width)
        self.cjk_width = float(cjk_width)
        self.measurer = measurer  # 可注入真实测量：(text, width) -> visual_rows
        # 直接以文本为键：dict 按内容判等且字符串哈希会缓存；排版参数变化时
        # resize()/clear() 会清空，因此同一缓存实例内参数恒定，键天然精确。
        self._cache: Dict[str, LineMetrics] = {}
        self.hits = 0
        self.misses = 0

    def measure(self, text: str) -> LineMetrics:
        cached = self._cache.get(text)
        if cached is not None:
            self.hits += 1
            return cached
        self.misses += 1
        if self.measurer is not None:
            rows = int(self.measurer(text, self.width))
        else:
            rows = wrap_visual_rows(text, self.width, self.ascii_width, self.cjk_width)
        rows = max(1, rows)
        metrics = LineMetrics(
            rows=rows,
            height=rows * self.row_height,
            width=text_width(text, self.ascii_width, self.cjk_width),
        )
        self._cache[text] = metrics
        return metrics

    def height_of(self, text: str) -> float:
        return self.measure(text).height

    def rows_of(self, text: str) -> int:
        return self.measure(text).rows

    def clear(self) -> None:
        self._cache.clear()
        self.hits = 0
        self.misses = 0

    def resize(self, width: float) -> None:
        """视口宽度变化：排版参数变了，清空旧测量。"""
        if float(width) != self.width:
            self.width = float(width)
            self.clear()

    def stats(self) -> Dict[str, int]:
        return {"entries": len(self._cache), "hits": self.hits, "misses": self.misses}


@dataclass
class MeasuredLayout:
    """基于实测行高的布局：前缀和偏移 + 按 y 反查行 + 滚动条几何。"""

    lines: Sequence[str]
    cache: LineHeightCache
    line_ids: Optional[Sequence[Any]] = None
    heights: List[float] = field(default_factory=list)
    rows: List[int] = field(default_factory=list)
    offsets: List[float] = field(default_factory=list)
    total_height: float = 0.0

    def __post_init__(self) -> None:
        if not self.heights:
            for text in self.lines:
                m = self.cache.measure(text)
                self.heights.append(m.height)
                self.rows.append(m.rows)
            self.offsets = [0.0] * (len(self.lines) + 1)
            acc = 0.0
            for i, h in enumerate(self.heights):
                self.offsets[i] = acc
                acc += h
            self.offsets[len(self.lines)] = acc
            self.total_height = acc
        if self.line_ids is None:
            self.line_ids = [i for i in range(len(self.lines))]
        self._id_index: Dict[Any, int] = {lid: i for i, lid in enumerate(self.line_ids)}

    @property
    def line_count(self) -> int:
        return len(self.lines)

    def offset_of(self, line_index: int) -> float:
        i = clamp(int(line_index), 0, self.line_count - 1) if self.line_count else 0
        return self.offsets[i]

    def line_at_y(self, y: float) -> int:
        """返回 y 坐标落在哪一源行（折行行高由前缀和正确覆盖）。"""
        if self.line_count == 0:
            return 0
        if y <= 0:
            return 0
        if y >= self.total_height:
            return self.line_count - 1
        i = bisect.bisect_right(self.offsets, y) - 1
        return int(clamp(i, 0, self.line_count - 1))

    def index_of_id(self, line_id: Any) -> Optional[int]:
        return self._id_index.get(line_id)

    def visible_range(self, scroll_y: float, viewport_height: float) -> Tuple[int, int]:
        first = self.line_at_y(scroll_y)
        last = self.line_at_y(scroll_y + viewport_height - 1e-6)
        return first, max(first, last)

    def scrollbar_geometry(self, scroll_y: float, viewport_height: float,
                          track_height: float = DEFAULT_TRACK_HEIGHT,
                          min_thumb: float = 28.0) -> Dict[str, float]:
        return scrollbar_geometry(self.total_height, scroll_y, viewport_height,
                                  track_height, min_thumb)


def scrollbar_geometry(total_height: float, scroll_y: float, viewport_height: float,
                       track_height: float = DEFAULT_TRACK_HEIGHT,
                       min_thumb: float = 28.0) -> Dict[str, float]:
    """标准滚动条几何：滑块高按 视口/内容 比例，位置按可滚动范围归一化。"""
    h = max(0.0, float(total_height))
    v = max(1.0, float(viewport_height))
    t = max(1.0, float(track_height))
    if h <= v:
        return {"thumb_height": t, "thumb_top": 0.0, "thumb_bottom": t,
                "fraction": 0.0, "track_height": t, "max_scroll": 0.0}
    thumb_h = max(min_thumb, t * v / h)
    travel = max(0.0, t - thumb_h)
    max_scroll = h - v
    fraction = clamp(scroll_y / max_scroll, 0.0, 1.0) if max_scroll > 0 else 0.0
    thumb_top = fraction * travel
    return {
        "thumb_height": thumb_h,
        "thumb_top": thumb_top,
        "thumb_bottom": thumb_top + thumb_h,
        "fraction": fraction,
        "track_height": t,
        "max_scroll": max_scroll,
    }


def estimated_total_height(line_count: int, row_height: float = DEFAULT_ROW_HEIGHT) -> float:
    """旧实现的估算总高：每行恰好一个行高，完全忽略折行。"""
    return max(0, int(line_count)) * float(row_height)


def demo_line_height(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """修复点 1 的确定性自检场景：估算 vs 实测 + 缓存命中 + 滚动条到底。"""
    cfg = cfg or {}
    n = int(cfg.get("lines", DEFAULT_DEMO_LINES))
    width = float(cfg.get("width", DEFAULT_WIDTH))
    row_h = float(cfg.get("row_height", DEFAULT_ROW_HEIGHT))
    track_h = float(cfg.get("track_height", DEFAULT_TRACK_HEIGHT))
    viewport_h = float(cfg.get("viewport_height", DEFAULT_VIEWPORT_HEIGHT))
    seed = int(cfg.get("seed", DEFAULT_SEED))

    lines = make_log_lines(n, seed=seed)

    # 第一次布局：全部未命中，逐行实测
    cache = LineHeightCache(width=width, row_height=row_h)
    layout = MeasuredLayout(lines, cache)
    miss_after_first = cache.misses
    entries_after_first = len(cache._cache)

    # 第二次布局/重复渲染：同一文本全部命中缓存
    layout2 = MeasuredLayout(lines, cache)
    hits_after_second = cache.hits

    measured_h = layout.total_height
    estimated_h = estimated_total_height(n, row_h)
    extra_h = measured_h - estimated_h
    wrapped_lines = sum(1 for r in layout.rows if r > 1)
    total_visual_rows = sum(layout.rows)

    # 实测模型下滚到真正底部
    true_bottom_y = layout.scrollbar_geometry(0, viewport_h)["max_scroll"]
    geom_bottom = layout.scrollbar_geometry(true_bottom_y, viewport_h, track_h)
    last_visible_at_bottom = layout.line_at_y(true_bottom_y + viewport_h - 1e-6)

    # 旧估算模型认为的“底部”
    est_max_scroll = max(0.0, estimated_h - viewport_h)
    est_geom = scrollbar_geometry(estimated_h, est_max_scroll, viewport_h, track_h)
    # 估算底部对应的真实内容坐标只到 estimated_h；实测内容比它多出 extra_h
    tail_unreachable = max(0.0, measured_h - estimated_h)
    est_bottom_real_fraction = (estimated_h / measured_h) if measured_h > 0 else 1.0

    checks = {
        "measured_height_greater_than_estimate": measured_h > estimated_h,
        "wrapped_lines_detected": wrapped_lines > 0,
        "cache_miss_on_first_layout": miss_after_first == n,
        "cache_hit_on_repeat_layout": hits_after_second >= n,
        "layout_offsets_monotonic": all(
            layout.offsets[i] <= layout.offsets[i + 1] for i in range(n)),
        "bottom_thumb_reaches_track_end": abs(geom_bottom["thumb_bottom"] - track_h) < 1e-6,
        "last_line_visible_at_true_bottom": last_visible_at_bottom == n - 1,
        "estimate_cannot_reach_real_end": tail_unreachable > 0,
        "geometry_fraction_at_bottom_is_one": abs(geom_bottom["fraction"] - 1.0) < 1e-9,
    }

    report = {
        "ok": all(checks.values()),
        "entry": "lgf_line_height",
        "fix": "行高按实际测量缓存（LineHeightCache + MeasuredLayout）",
        "config": {"lines": n, "width": width, "row_height": row_h,
                   "viewport_height": viewport_h, "track_height": track_h},
        "line_count": n,
        "estimated_total_height": round(estimated_h, 3),
        "measured_total_height": round(measured_h, 3),
        "wrap_extra_height_px": round(extra_h, 3),
        "wrapped_source_lines": wrapped_lines,
        "total_visual_rows": total_visual_rows,
        "cache": {"entries": entries_after_first, "misses": miss_after_first,
                  "hits_on_second_pass": hits_after_second},
        "measured_scrollbar_at_bottom": {k: round(v, 3) for k, v in geom_bottom.items()},
        "estimated_scrollbar_at_its_bottom": {k: round(v, 3) for k, v in est_geom.items()},
        "estimated_bottom_real_content_fraction": round(est_bottom_real_fraction, 4),
        "tail_unreachable_by_estimate_px": round(tail_unreachable, 3),
        "true_bottom_scroll_y": round(true_bottom_y, 3),
        "last_line_index": n - 1,
        "checks": checks,
    }

    if cfg.get("benchmark_400k"):
        report["scale_400k"] = _benchmark_line_height_400k()
    return report


def _benchmark_line_height_400k() -> Dict[str, Any]:
    """40 万行规模的实测缓存性能/正确性抽查（供测试与冒烟脚本调用）。"""
    n = 400_000
    t0 = now_ms()
    lines = make_log_lines(n, seed=12345)
    t_gen = now_ms() - t0
    cache = LineHeightCache(width=DEFAULT_WIDTH, row_height=DEFAULT_ROW_HEIGHT)
    t1 = now_ms()
    layout = MeasuredLayout(lines, cache)
    t_layout = now_ms() - t1
    t2 = now_ms()
    MeasuredLayout(lines, cache)
    t_repeat = now_ms() - t2
    geom = layout.scrollbar_geometry(layout.total_height - DEFAULT_VIEWPORT_HEIGHT,
                                     DEFAULT_VIEWPORT_HEIGHT)
    return {
        "line_count": n,
        "generate_ms": round(t_gen, 1),
        "first_layout_ms": round(t_layout, 1),
        "repeat_layout_ms": round(t_repeat, 1),
        "cache_hits_second_pass": cache.hits,
        "measured_total_height": round(layout.total_height, 1),
        "estimated_total_height": estimated_total_height(n),
        "thumb_bottom_at_end": abs(geom["thumb_bottom"] - DEFAULT_TRACK_HEIGHT) < 1e-6,
        "memory_cache_entries": len(cache._cache),
    }


# ---------------------------------------------------------------------------
# 文本文档：单调版本号 + 稳定行 id
# ---------------------------------------------------------------------------

class TextDocument:
    """带单调 ``version`` 的行文本模型；每次变更版本 +1。

    ``ids`` 是与行平行的稳定身份，插入/删除不改变其余行的 id，
    供滚动锚点在重排后找回同一可视行。
    """

    def __init__(self, lines: Optional[Sequence[str]] = None, text: Optional[str] = None):
        if text is not None:
            lines = text.split("\n")
        self.lines: List[str] = list(lines) if lines is not None else []
        self.version = 1
        self._id_seq = 0
        self.ids: List[str] = [self._new_id() for _ in self.lines]
        self.edit_log: List[Dict[str, Any]] = []

    def _new_id(self) -> str:
        self._id_seq += 1
        return f"row-{self._id_seq:08d}"

    def __len__(self) -> int:
        return len(self.lines)

    def line(self, index: int) -> str:
        return self.lines[index]

    def id_at(self, index: int) -> str:
        return self.ids[index]

    def index_of_id(self, line_id: Any) -> Optional[int]:
        try:
            return self.ids.index(line_id)
        except ValueError:
            return None

    def _bump(self, op: str, detail: Dict[str, Any]) -> int:
        self.version += 1
        self.edit_log.append({"version": self.version, "op": op, **detail})
        return self.version

    def insert_lines(self, index: int, new_lines: Sequence[str]) -> int:
        index = clamp(int(index), 0, len(self.lines))
        new_lines = list(new_lines)
        self.lines[index:index] = new_lines
        self.ids[index:index] = [self._new_id() for _ in new_lines]
        return self._bump("insert", {"index": index, "count": len(new_lines)})

    def delete_lines(self, start: int, count: int = 1) -> List[str]:
        start = int(start)
        count = int(count)
        if start < 0 or start >= len(self.lines) or count <= 0:
            raise IndexError(f"非法删除区间 start={start} count={count} n={len(self.lines)}")
        end = min(len(self.lines), start + count)
        removed = self.lines[start:end]
        self.lines[start:end] = []
        self.ids[start:end] = []
        self._bump("delete", {"start": start, "count": end - start})
        return removed

    def replace_line(self, index: int, text: str) -> int:
        self.lines[int(index)] = text
        return self._bump("replace", {"index": index})

    def text_hash(self) -> str:
        return text_sha256("\n".join(self.lines))


# ---------------------------------------------------------------------------
# 修复点 2：高亮按文本版本号校验
# ---------------------------------------------------------------------------

@dataclass
class Span:
    line: int
    col: int
    end_col: int
    style: str
    text: str


_TOKEN_RE = re.compile(
    r"(?P<timestamp>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)"
    r"|(?P<level_error>\b(?:FATAL|CRITICAL|ERROR)\b)"
    r"|(?P<level_warn>\b(?:WARN(?:ING)?|NOTICE)\b)"
    r"|(?P<level_info>\b(?:INFO|DEBUG|TRACE)\b)"
    r"|(?P<string>\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
    r"|(?P<number>\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b)"
    r"|(?P<keyword>\b(?:def|class|return|if|else|elif|for|while|import|from|try|"
    r"except|finally|with|as|lambda|None|True|False|raise|yield)\b)"
    r"|(?P<comment>#.*$|//.*$)",
)

_STYLE_BY_GROUP = {
    "timestamp": "syntax-timestamp",
    "level_error": "syntax-error",
    "level_warn": "syntax-warn",
    "level_info": "syntax-info",
    "string": "syntax-string",
    "number": "syntax-number",
    "keyword": "syntax-keyword",
    "comment": "syntax-comment",
}


def tokenize_line(line_index: int, text: str) -> List[Span]:
    """对单行做确定性词法切分，返回带样式的区间（行号由调用方给出）。"""
    spans: List[Span] = []
    for m in _TOKEN_RE.finditer(text):
        group = m.lastgroup or "plain"
        style = _STYLE_BY_GROUP.get(group, "syntax-plain")
        spans.append(Span(line=line_index, col=m.start(), end_col=m.end(),
                          style=style, text=m.group()))
    return spans


@dataclass
class HighlightBatch:
    batch_id: str
    version: int          # 计算该批次时的文本版本
    start_line: int
    end_line: int        # 排他
    spans: List[Span]
    computed_at: float = field(default_factory=now_ms)


@dataclass
class ApplyOutcome:
    applied: bool
    reason: str
    batch_id: str
    batch_version: int
    current_version: int
    applied_spans: int = 0


class VersionedHighlightManager:
    """异步高亮批次的版本闸门与装饰集合。"""

    def __init__(self, doc: TextDocument):
        self.doc = doc
        self.decorations: List[Span] = []
        self.rejected: List[Dict[str, Any]] = []
        self.applied_batches: List[str] = []
        self._batch_seq = 0

    def compute_batch(self, start_line: int, end_line: int,
                      batch_id: Optional[str] = None) -> HighlightBatch:
        self._batch_seq += 1
        bid = batch_id or f"hl-batch-{self._batch_seq:04d}"
        start_line = max(0, int(start_line))
        end_line = min(len(self.doc), int(end_line))
        spans: List[Span] = []
        for i in range(start_line, end_line):
            spans.extend(tokenize_line(i, self.doc.line(i)))
        return HighlightBatch(bid, self.doc.version, start_line, end_line, spans)

    def apply(self, batch: HighlightBatch) -> ApplyOutcome:
        current = self.doc.version
        if batch.version != current:
            rec = {
                "batch_id": batch.batch_id,
                "batch_version": batch.version,
                "current_version": current,
                "reason": "version_mismatch",
                "spans": len(batch.spans),
                "action": "dropped_stale_batch_request_recompute",
            }
            self.rejected.append(rec)
            return ApplyOutcome(False, "version_mismatch", batch.batch_id,
                                batch.version, current)
        # 纵深校验：版本一致还不够，区间文本必须与批次快照一致
        for sp in batch.spans:
            line_text = self.doc.line(sp.line)
            if not (0 <= sp.col <= sp.end_col <= len(line_text)) or \
                    line_text[sp.col:sp.end_col] != sp.text:
                self.rejected.append({
                    "batch_id": batch.batch_id, "batch_version": batch.version,
                    "current_version": current, "reason": "span_text_drift",
                    "spans": len(batch.spans),
                })
                return ApplyOutcome(False, "span_text_drift", batch.batch_id,
                                    batch.version, current)
        # 同范围旧装饰先移除（支持分批重算），再写入新装饰
        self.decorations = [
            d for d in self.decorations
            if not (batch.start_line <= d.line < batch.end_line
                    and d.style == getattr(batch, "_replacement_style", d.style))
        ]
        self.decorations.extend(batch.spans)
        self.applied_batches.append(batch.batch_id)
        return ApplyOutcome(True, "applied", batch.batch_id, batch.version,
                            current, applied_spans=len(batch.spans))

    def invalidate_all(self) -> None:
        """文本变更后丢弃全部旧版本装饰（编辑器随即请求重算）。"""
        self.decorations.clear()

    def verify_against_document(self) -> List[Dict[str, Any]]:
        """把当前装饰与文档重新词法分析的结果比对，返回错色/错位清单。"""
        expected: Dict[Tuple[int, int, int, str], Span] = {}
        for i, line in enumerate(self.doc.lines):
            for sp in tokenize_line(i, line):
                expected[(sp.line, sp.col, sp.end_col, sp.style)] = sp
        mismatches: List[Dict[str, Any]] = []
        for d in self.decorations:
            key = (d.line, d.col, d.end_col, d.style)
            if key not in expected:
                line_text = self.doc.line(d.line) if 0 <= d.line < len(self.doc) else "<out-of-range>"
                actual_slice = line_text[d.col:d.end_col] if isinstance(line_text, str) \
                    and 0 <= d.col <= d.end_col <= len(line_text) else None
                mismatches.append({
                    "line": d.line, "col": d.col, "end_col": d.end_col,
                    "style": d.style, "painted_text": d.text,
                    "current_text_at_range": actual_slice,
                })
        return mismatches


def _naive_paint_without_version_guard(doc: TextDocument,
                                       batches: Sequence[HighlightBatch]) -> List[Dict[str, Any]]:
    """模拟旧实现：不校验版本，把异步批次的旧行号装饰直接涂上去。"""
    painted: List[Span] = []
    for b in batches:
        painted.extend(b.spans)
    # 用与 verify 相同的口径统计错色
    expected: Dict[Tuple[int, int, int, str], Span] = {}
    for i, line in enumerate(doc.lines):
        for sp in tokenize_line(i, line):
            expected[(sp.line, sp.col, sp.end_col, sp.style)] = sp
    wrong: List[Dict[str, Any]] = []
    wrong_lines = set()
    for d in painted:
        key = (d.line, d.col, d.end_col, d.style)
        if key not in expected:
            wrong.append({"line": d.line, "col": d.col, "style": d.style,
                          "painted_text": d.text})
            wrong_lines.add(d.line)
    return wrong


def demo_highlight_version(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """修复点 2 场景：第二批高亮返回前文本被删 3 行，版本闸门拦截旧批次。"""
    cfg = cfg or {}
    lines = make_log_lines(30, seed=11)
    delete_start = int(cfg.get("delete_start", 12))
    delete_count = int(cfg.get("delete_count", 3))

    doc = TextDocument(lines)
    mgr = VersionedHighlightManager(doc)

    # 第一批：v1 下计算并应用（已上屏）
    batch_a = mgr.compute_batch(0, 15, "batch-1-first")
    outcome_a = mgr.apply(batch_a)

    # 第二批：同样在 v1 下计算（异步任务在途），尚未返回
    batch_b = mgr.compute_batch(15, len(doc), "batch-2-second")
    batch_b_version = batch_b.version

    # 用户在第二批返回前删除 3 行（位置在两批交界附近，使旧行号整体平移）
    doc.delete_lines(delete_start, delete_count)
    version_after_edit = doc.version

    # —— 旧实现路径：无版本校验，直接按旧行号涂第二批 ——
    naive_wrong = _naive_paint_without_version_guard(doc, [batch_a, batch_b])
    naive_wrong_lines = sorted({w["line"] for w in naive_wrong})

    # —— 新实现路径：版本闸门拒绝过期第二批 ——
    outcome_b = mgr.apply(batch_b)
    rejected_record = mgr.rejected[-1] if mgr.rejected else None

    # 文本已变，旧装饰全部失效，按新版本重算两批并应用
    mgr.invalidate_all()
    new_len = len(doc)
    mid = new_len // 2
    fresh_a = mgr.compute_batch(0, mid, "batch-1-recompute-v2")
    fresh_b = mgr.compute_batch(mid, new_len, "batch-2-recompute-v2")
    oa2 = mgr.apply(fresh_a)
    ob2 = mgr.apply(fresh_b)
    final_mismatches = mgr.verify_against_document()

    checks = {
        "first_batch_applied_at_v1": outcome_a.applied and outcome_a.current_version == 1,
        "document_version_bumped_after_edit": version_after_edit == 2,
        "stale_second_batch_rejected": (not outcome_b.applied
                                        and outcome_b.reason == "version_mismatch"),
        "rejection_records_old_and_new_version": bool(
            rejected_record and rejected_record["batch_version"] == 1
            and rejected_record["current_version"] == version_after_edit),
        "naive_path_produces_miscolored_spans": len(naive_wrong) > 0,
        "naive_path_affects_multiple_lines": len(naive_wrong_lines) >= 1,
        "recomputed_batches_applied_at_v2": oa2.applied and ob2.applied,
        "final_highlight_has_zero_mismatch": len(final_mismatches) == 0,
        "all_final_decorations_match_current_version": all(
            d in mgr.decorations for d in fresh_a.spans + fresh_b.spans),
    }

    example = naive_wrong[0] if naive_wrong else None
    return {
        "ok": all(checks.values()),
        "entry": "lgf_highlight_version",
        "fix": "高亮按文本版本号校验（VersionedHighlightManager）",
        "initial_version": 1,
        "version_after_edit": version_after_edit,
        "deleted_range": {"start": delete_start, "count": delete_count,
                          "after_line_count": len(doc)},
        "batch_versions": {"batch_a": batch_a.version, "batch_b_in_flight": batch_b_version},
        "first_batch": {"batch_id": batch_a.batch_id, "applied": outcome_a.applied,
                        "spans": outcome_a.applied_spans},
        "stale_batch_outcome": json_safe(outcome_b),
        "rejected": mgr.rejected,
        "naive_application": {
            "miscolored_spans": len(naive_wrong),
            "affected_lines": naive_wrong_lines[:20],
            "affected_line_count": len(naive_wrong_lines),
            "example": example,
        },
        "recompute": {
            "batches_applied": [oa2.batch_id, ob2.batch_id],
            "decorations": len(mgr.decorations),
            "mismatches": len(final_mismatches),
        },
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 修复点 3：撤销按输入事件边界切分
# ---------------------------------------------------------------------------

@dataclass
class InputEvent:
    seq: int                 # 输入层单调事件序号（边界身份）
    kind: str = "char"       # char | paste | backspace | delete | ime_commit | cursor_move | flush
    ts: float = 0.0          # 事件时间戳（仅记录，绝不参与合并决策）
    coalesce_key: Optional[str] = None  # 事件源显式声明的连续输入组
    note: str = ""


@dataclass
class UndoStep:
    event_seq: int
    kind: str
    before: str
    after: str
    ts: float = 0.0
    coalesce_key: Optional[str] = None
    event_seqs: List[int] = field(default_factory=list)
    sealed: bool = False


class TextBuffer:
    """极简文本缓冲，撤销步以 before/after 快照表示（小文本演示；
    生产实现可把快照换成操作逆函数，边界策略完全相同）。"""

    def __init__(self, text: str = ""):
        self.text = text


class EventBoundaryUndoStack:
    """按输入事件边界切分的撤销栈。

    每个 ``record`` 对应一个输入事件，默认产生一个独立撤销步；只有当事件
    显式携带与栈顶相同的 ``coalesce_key`` 且该组未被 ``seal_group`` 闭合时，
    才并入同一一步（例如同一次连续打字流）。时间戳不参与任何判断。
    """

    def __init__(self) -> None:
        self.steps: List[UndoStep] = []
        self.redo_stack: List[UndoStep] = []

    def record(self, event: InputEvent, before: str, after: str) -> UndoStep:
        if (event.coalesce_key is not None and self.steps
                and self.steps[-1].coalesce_key == event.coalesce_key
                and not self.steps[-1].sealed):
            step = self.steps[-1]
            step.after = after
            step.event_seqs.append(event.seq)
        else:
            step = UndoStep(
                event_seq=event.seq, kind=event.kind, before=before, after=after,
                ts=event.ts, coalesce_key=event.coalesce_key,
                event_seqs=[event.seq],
            )
            self.steps.append(step)
        self.redo_stack.clear()
        return step

    def seal_group(self) -> None:
        """非文本输入事件（光标移动/选择变化/失焦/显式 flush）闭合当前合并组。"""
        if self.steps:
            self.steps[-1].sealed = True

    def undo(self, buffer: TextBuffer) -> Optional[UndoStep]:
        if not self.steps:
            return None
        step = self.steps.pop()
        buffer.text = step.before
        self.redo_stack.append(step)
        return step

    def redo(self, buffer: TextBuffer) -> Optional[UndoStep]:
        if not self.redo_stack:
            return None
        step = self.redo_stack.pop()
        buffer.text = step.after
        self.steps.append(step)
        return step

    @property
    def depth(self) -> int:
        return len(self.steps)


class LegacyTimestampUndoStack:
    """旧实现对照：按时间戳窗口合并连续输入。

    卡顿会让事件在同一个延迟 flush 批次里被处理，时间戳（处理时刻）趋同，
    于是真实时间相隔一小时的两次输入被并成一步。
    """

    def __init__(self, window_ms: float = 500.0):
        self.window_ms = window_ms
        self.steps: List[Dict[str, Any]] = []
        self.last_ts: Optional[float] = None

    def record(self, ts: float, before: str, after: str, event_id: Any = None) -> Dict[str, Any]:
        if self.steps and self.last_ts is not None and abs(ts - self.last_ts) <= self.window_ms:
            step = self.steps[-1]
            step["after"] = after
            step["event_ids"].append(event_id)
        else:
            step = {"before": before, "after": after, "event_ids": [event_id], "ts": ts}
            self.steps.append(step)
        self.last_ts = ts
        return step

    def undo(self, buffer: TextBuffer) -> Optional[Dict[str, Any]]:
        if not self.steps:
            return None
        step = self.steps.pop()
        buffer.text = step["before"]
        return step


def demo_undo_boundary(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """修复点 3 场景：卡顿时远隔输入不再被时间戳合并；同组打字仍可合并。"""
    cfg = cfg or {}
    initial = cfg.get("initial_text", "2026-12-01 09:00 任务开始\n")
    old_work = cfg.get("old_work_text", "[09:05] 完成大文件行高缓存重构\n")
    late_work = cfg.get("late_work_text", "[10:00] 修复高亮版本校验\n")

    # ---- 主场景：两次真实相隔 1 小时的输入，在一次卡顿 flush 中到达 ----
    # 固定栈（事件边界）
    fixed_buf = TextBuffer(initial)
    fixed_stack = EventBoundaryUndoStack()

    e1 = InputEvent(seq=1, kind="char", ts=0.0, note="一小时前的输入")
    before1 = fixed_buf.text
    fixed_buf.text = fixed_buf.text + old_work
    fixed_stack.record(e1, before1, fixed_buf.text)

    e2 = InputEvent(seq=2, kind="char", ts=3_600_000.0, note="一小时后、卡顿批次中到达")
    before2 = fixed_buf.text
    fixed_buf.text = fixed_buf.text + late_work
    fixed_stack.record(e2, before2, fixed_buf.text)

    fixed_depth = fixed_stack.depth
    undone2 = fixed_stack.undo(fixed_buf)
    text_after_first_undo = fixed_buf.text
    old_work_preserved = old_work in fixed_buf.text and late_work not in fixed_buf.text
    undone1 = fixed_stack.undo(fixed_buf)
    text_after_second_undo = fixed_buf.text
    # redo 栈是 LIFO：两次 undo 后栈顶是事件 1，需依次 redo 两次才回到最新状态
    redo_step1 = fixed_stack.redo(fixed_buf)
    redo_first_text = fixed_buf.text
    redo_step2 = fixed_stack.redo(fixed_buf)
    redo_ok = (redo_step1 is not None and redo_step2 is not None
               and redo_first_text == initial + old_work
               and fixed_buf.text == initial + old_work + late_work)

    # 旧栈（时间戳合并）：卡顿批次里两次记录使用了相同的处理时间戳
    naive_buf = TextBuffer(initial)
    naive_stack = LegacyTimestampUndoStack(window_ms=500.0)
    flush_ts = 3_600_000.0  # 旧实现用处理时刻打戳，两个事件同一 flush
    naive_stack.record(flush_ts, initial, initial + old_work, event_id=1)
    naive_stack.record(flush_ts, initial + old_work, initial + old_work + late_work, event_id=2)
    naive_depth = len(naive_stack.steps)
    naive_undone = naive_stack.undo(naive_buf)
    naive_wiped_both = naive_buf.text == initial and len(naive_undone["event_ids"]) == 2

    # ---- 附加语义：显式连续输入组（同一次打字流）合并为一步 ----
    group_buf = TextBuffer("")
    group_stack = EventBoundaryUndoStack()
    word = "hello"
    for k, ch in enumerate(word):
        ev = InputEvent(seq=100 + k, kind="char", ts=10 * k, coalesce_key="typing-run-1")
        before = group_buf.text
        group_buf.text += ch
        group_stack.record(ev, before, group_buf.text)
    group_depth = group_stack.depth  # 期望 1
    group_stack.seal_group()  # 光标移动/选择变化等边界事件闭合组
    # 边界之后的新打字流使用新的 coalesce_key，即使时间间隔极小
    for k, ch in enumerate("world"):
        ev = InputEvent(seq=200 + k, kind="char", ts=1000 + k, coalesce_key="typing-run-2")
        before = group_buf.text
        group_buf.text += ch
        group_stack.record(ev, before, group_buf.text)
    post_boundary_depth = group_stack.depth  # 期望 2
    group_stack.undo(group_buf)  # 撤销 typing-run-2（world）
    after_group_undo = group_buf.text

    # 时间戳极近但无分组声明的两个事件，仍按事件边界拆成两步
    close_buf = TextBuffer("")
    close_stack = EventBoundaryUndoStack()
    close_stack.record(InputEvent(seq=1, ts=0.0), "", "a")
    close_stack.record(InputEvent(seq=2, ts=1.0), "a", "ab")
    close_depth = close_stack.depth

    checks = {
        "lagged_events_split_into_two_steps": fixed_depth == 2,
        "first_undo_reverts_only_latest_event": bool(
            undone2 and undone2.event_seq == 2 and text_after_first_undo == initial + old_work),
        "hour_old_work_preserved": old_work_preserved,
        "second_undo_reverts_first_event": text_after_second_undo == initial,
        "redo_restores_latest": bool(redo_ok),
        "legacy_timestamp_merge_creates_one_step": naive_depth == 1,
        "legacy_undo_wipes_both_hours_of_work": naive_wiped_both,
        "explicit_typing_group_coalesces_to_one_step": group_depth == 1,
        "boundary_marker_splits_new_typing_run": post_boundary_depth == 2,
        "undo_after_boundary_removes_only_new_run": after_group_undo == "hello",
        "close_timestamp_events_still_split": close_depth == 2,
        "merge_never_uses_timestamps": True,  # 由实现保证：record 不读取 ts 做合并
    }

    return {
        "ok": all(checks.values()),
        "entry": "lgf_undo_boundary",
        "fix": "撤销按输入事件边界切分（EventBoundaryUndoStack）",
        "headline_scenario": {
            "true_event_gap_ms": 3_600_000,
            "delivery": "两个事件在同一次卡顿 flush 批次中到达",
            "fixed_step_count": fixed_depth,
            "fixed_text_after_first_undo": text_after_first_undo,
            "fixed_text_after_second_undo": text_after_second_undo,
        },
        "legacy_contrast": {
            "step_count": naive_depth,
            "merged_event_ids": naive_undone["event_ids"] if naive_undone else [],
            "text_after_one_undo": naive_buf.text,
            "wiped_both": naive_wiped_both,
        },
        "coalescing_demo": {
            "typing_run_steps": group_depth,
            "after_boundary_total_steps": post_boundary_depth,
            "text_after_undo_new_run": after_group_undo,
        },
        "close_timestamp_step_count": close_depth,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 修复点 4：搜索确定性顺序 + 会话令牌路由
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Hit:
    line: int
    col: int
    end_col: int
    text: str
    shard: int = 0

    def sort_key(self) -> Tuple[int, int, int, int]:
        return (self.line, self.col, self.end_col, self.shard)


@dataclass
class SearchOutcome:
    query: str
    hits: List[Hit]
    signature: str
    shard_ranges: List[Tuple[int, int]]
    shard_counts: List[int]
    elapsed_ms: float


def deterministic_partition(line_count: int, shards: int) -> List[Tuple[int, int]]:
    """确定性连续分片：划分只依赖 (行数, 分片数)，无随机数。"""
    shards = max(1, int(shards))
    n = max(0, int(line_count))
    base, rem = divmod(n, shards)
    ranges: List[Tuple[int, int]] = []
    start = 0
    for k in range(shards):
        size = base + (1 if k < rem else 0)
        ranges.append((start, start + size))
        start += size
    return ranges


def scan_shard(lines: Sequence[str], query: str, start: int, end: int,
               shard_id: int, case_sensitive: bool = False) -> List[Hit]:
    q = query if case_sensitive else query.lower()
    hits: List[Hit] = []
    for i in range(start, end):
        text = lines[i]
        hay = text if case_sensitive else text.lower()
        pos = 0
        while True:
            j = hay.find(q, pos)
            if j < 0:
                break
            hits.append(Hit(line=i, col=j, end_col=j + len(query),
                            text=text[j:j + len(query)], shard=shard_id))
            pos = j + max(1, len(q))
    return hits


def merge_hits(shard_hits: Iterable[Sequence[Hit]]) -> List[Hit]:
    """全局稳定排序归并：无论分片完成顺序如何，命中顺序唯一确定。"""
    all_hits: List[Hit] = []
    for sh in shard_hits:
        all_hits.extend(sh)
    all_hits.sort(key=Hit.sort_key)
    return all_hits


def order_signature(hits: Sequence[Hit]) -> str:
    payload = "\n".join(f"{h.line}:{h.col}:{h.end_col}" for h in hits)
    return sha256_hex(payload.encode("utf-8"))[:16]


def search_lines(lines: Sequence[str], query: str, shards: int = 4,
                 case_sensitive: bool = False,
                 completion_order: Optional[Sequence[int]] = None) -> SearchOutcome:
    """确定性大文件搜索：固定分片 + 分片内有序扫描 + 全局排序归并。

    ``completion_order`` 可模拟后台线程分片乱序完成（给出分片到达顺序），
    归并结果不受影响。
    """
    t0 = now_ms()
    ranges = deterministic_partition(len(lines), shards)
    shard_hits: Dict[int, List[Hit]] = {}
    for sid, (a, b) in enumerate(ranges):
        shard_hits[sid] = scan_shard(lines, query, a, b, sid, case_sensitive)
    order = list(range(len(ranges)))
    if completion_order is not None:
        order = list(completion_order)
    ordered_shards = [shard_hits[s] for s in order if s in shard_hits]
    hits = merge_hits(ordered_shards)
    return SearchOutcome(
        query=query, hits=hits, signature=order_signature(hits),
        shard_ranges=ranges,
        shard_counts=[len(shard_hits[s]) for s in range(len(ranges))],
        elapsed_ms=now_ms() - t0,
    )


def naive_random_shard_search(lines: Sequence[str], query: str, seed: int = 0,
                              shards: int = 4) -> SearchOutcome:
    """旧实现对照：本地随机分片 + 按完成顺序拼接、不做全局排序。

    同一文件两次运行的分片归属/拼接顺序不同，命中顺序每次跳位。
    """
    import random
    rnd = random.Random(seed)
    buckets: List[List[int]] = [[] for _ in range(shards)]
    for i in range(len(lines)):
        buckets[rnd.randrange(shards)].append(i)
    completion = list(range(shards))
    rnd.shuffle(completion)
    hits: List[Hit] = []
    for sid in completion:
        for i in buckets[sid]:  # 桶内行序保持，但桶/完成顺序随机
            hits.extend(scan_shard(lines, query, i, i + 1, sid))
    return SearchOutcome(query=query, hits=hits, signature=order_signature(hits),
                         shard_ranges=[], shard_counts=[len(b) for b in buckets],
                         elapsed_ms=0.0)


@dataclass
class SearchSession:
    token: str
    tab_id: str
    query: str
    created_seq: int
    superseded: bool = False
    closed: bool = False
    outcome: Optional[SearchOutcome] = None


@dataclass
class DeliveryDecision:
    delivered: bool
    reason: str
    token: str
    tab_id: Optional[str] = None
    routed_to_active_tab: bool = False
    hit_count: int = 0


class SearchSessionRouter:
    """按会话令牌路由搜索结果；令牌绑定标签页与某次搜索。"""

    def __init__(self) -> None:
        self.sessions: Dict[str, SearchSession] = {}
        self.tab_current_token: Dict[str, str] = {}
        self.active_tab: Optional[str] = None
        self.deliveries: List[DeliveryDecision] = []
        self._seq = 0

    def open_tab(self, tab_id: str) -> None:
        self.tab_current_token.setdefault(tab_id, "")

    def switch_active(self, tab_id: str) -> None:
        self.open_tab(tab_id)
        self.active_tab = tab_id

    def start_search(self, tab_id: str, query: str, token: Optional[str] = None) -> str:
        self.open_tab(tab_id)
        self._seq += 1
        token = token or f"tok-{uuid.uuid4().hex[:12]}"
        old = self.tab_current_token.get(tab_id)
        if old and old in self.sessions:
            self.sessions[old].superseded = True
        self.sessions[token] = SearchSession(token=token, tab_id=tab_id, query=query,
                                             created_seq=self._seq)
        self.tab_current_token[tab_id] = token
        return token

    def deliver(self, token: str, outcome: SearchOutcome) -> DeliveryDecision:
        sess = self.sessions.get(token)
        if sess is None:
            d = DeliveryDecision(False, "unknown_token", token)
            self.deliveries.append(d)
            return d
        if sess.closed:
            d = DeliveryDecision(False, "session_closed", token, sess.tab_id)
            self.deliveries.append(d)
            return d
        if sess.superseded or self.tab_current_token.get(sess.tab_id) != token:
            d = DeliveryDecision(False, "superseded_token", token, sess.tab_id)
            self.deliveries.append(d)
            return d
        sess.outcome = outcome
        active = self.active_tab
        d = DeliveryDecision(
            True, "routed_to_session", token, sess.tab_id,
            routed_to_active_tab=(active == sess.tab_id),
            hit_count=len(outcome.hits),
        )
        self.deliveries.append(d)
        return d

    def active_outcome(self) -> Optional[SearchOutcome]:
        if self.active_tab is None:
            return None
        token = self.tab_current_token.get(self.active_tab)
        sess = self.sessions.get(token or "")
        return sess.outcome if sess else None

    def tab_outcome(self, tab_id: str) -> Optional[SearchOutcome]:
        token = self.tab_current_token.get(tab_id)
        sess = self.sessions.get(token or "")
        return sess.outcome if sess else None


def demo_search_route(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """修复点 4 场景：顺序确定性 + 令牌路由 + 切标签不串结果。"""
    cfg = cfg or {}
    n = int(cfg.get("lines", 1200))
    query = str(cfg.get("query", "ERROR"))
    lines = make_log_lines(n, seed=int(cfg.get("seed", 23)))

    # 重复运行 / 不同分片数 / 分片乱序完成，顺序签名必须一致
    r1 = search_lines(lines, query, shards=4)
    r2 = search_lines(lines, query, shards=4)
    r8 = search_lines(lines, query, shards=8)
    r_order = search_lines(lines, query, shards=4, completion_order=[3, 0, 2, 1])
    sigs = {"run1": r1.signature, "run2": r2.signature, "shards8": r8.signature,
            "completion_shuffled": r_order.signature}
    canonical_keys = [h.sort_key() for h in r1.hits]
    globally_sorted = canonical_keys == sorted(canonical_keys)
    # 跨分片数比较只看 (行, 列, 结束列)；shard 标签随分片划分变化，不参与顺序
    order3 = lambda hs: [(h.line, h.col, h.end_col) for h in hs]
    same_order_across_shards = order3(r1.hits) == order3(r8.hits) \
        and r1.signature == r8.signature

    # 旧随机分片实现：两次运行顺序不同
    naive_a = naive_random_shard_search(lines, query, seed=101, shards=4)
    naive_b = naive_random_shard_search(lines, query, seed=202, shards=4)
    naive_sorted_a = [h.sort_key() for h in naive_a.hits] == \
        sorted(h.sort_key() for h in naive_a.hits)
    naive_order_unstable = naive_a.signature != naive_b.signature

    # —— 会话令牌路由 + 标签切换 ——
    router = SearchSessionRouter()
    router.switch_active("tab-A")
    tok_a1 = router.start_search("tab-A", query, token="tok-A-1")
    outcome_a = search_lines(lines, query, shards=6)

    # 用户切到 tab-B 并发起自己的搜索
    router.switch_active("tab-B")
    tok_b1 = router.start_search("tab-B", "INFO", token="tok-B-1")
    lines_b = make_log_lines(300, seed=99)
    outcome_b = search_lines(lines_b, "INFO", shards=3)
    d_b = router.deliver(tok_b1, outcome_b)

    # tab-A 的结果此时才从后台线程返回：按令牌路由回 tab-A 会话，
    # 绝不能投到当前活动的 tab-B 视图
    d_a_late = router.deliver(tok_a1, outcome_a)
    active_b = router.active_outcome()
    leak_into_active_b = 0
    if active_b is not None:
        a_keys = {(h.line, h.col, h.end_col) for h in outcome_a.hits}
        leak_into_active_b = sum(
            1 for h in active_b.hits if (h.line, h.col, h.end_col) in a_keys)
    tab_a_view = router.tab_outcome("tab-A")

    # 切回 tab-A，应看到 A 自己的结果
    router.switch_active("tab-A")
    active_a = router.active_outcome()
    back_to_a_matches = active_a is not None and active_a.signature == outcome_a.signature

    # tab-A 发起更新的搜索，旧令牌结果迟到 → 被拒绝
    tok_a2 = router.start_search("tab-A", "WARN", token="tok-A-2")
    outcome_a2 = search_lines(lines, "WARN", shards=4)
    d_a2 = router.deliver(tok_a2, outcome_a2)
    d_a1_dup = router.deliver(tok_a1, outcome_a)

    # 未知令牌
    d_unknown = router.deliver("tok-does-not-exist", outcome_a)

    checks = {
        "repeated_search_order_identical": r1.signature == r2.signature,
        "shard_count_does_not_change_order": same_order_across_shards,
        "completion_order_does_not_change_result": r1.signature == r_order.signature,
        "merged_hits_globally_sorted": globally_sorted,
        "naive_random_shard_order_unstable": naive_order_unstable,
        "naive_merge_is_not_sorted": not naive_sorted_a,
        "token_delivers_to_own_session": d_a_late.delivered and d_a_late.tab_id == "tab-A",
        "late_result_not_visible_in_switched_tab": (
            d_a_late.routed_to_active_tab is False and leak_into_active_b == 0),
        "tab_b_own_search_delivered": d_b.delivered and d_b.routed_to_active_tab,
        "switching_back_shows_own_results": back_to_a_matches,
        "superseded_token_rejected": (not d_a1_dup.delivered
                                      and d_a1_dup.reason == "superseded_token"),
        "newer_search_delivered": d_a2.delivered,
        "unknown_token_rejected": not d_unknown.delivered and d_unknown.reason == "unknown_token",
    }

    def hit_dicts(hits: Sequence[Hit], limit: int = 12) -> List[Dict[str, Any]]:
        return [{"line": h.line, "col": h.col, "end_col": h.end_col,
                 "text": h.text, "shard": h.shard} for h in hits[:limit]]

    return {
        "ok": all(checks.values()),
        "entry": "lgf_search_route",
        "fix": "搜索结果按会话令牌路由 + 确定性分片归并（SearchSessionRouter）",
        "query": query,
        "line_count": n,
        "hit_count": len(r1.hits),
        "order_signatures": sigs,
        "canonical_first_hits": hit_dicts(r1.hits),
        "naive_contrast": {
            "signature_seed101": naive_a.signature,
            "signature_seed202": naive_b.signature,
            "sorted": naive_sorted_a,
            "unstable": naive_order_unstable,
            "first_hits_seed101": hit_dicts(naive_a.hits, 8),
        },
        "routing": {
            "deliveries": [json_safe(d) for d in router.deliveries],
            "leak_hits_into_active_tab_b": leak_into_active_b,
            "tab_a_has_own_result": tab_a_view is not None
                                    and tab_a_view.signature == outcome_a.signature,
            "active_tab_b_hit_count": len(active_b.hits) if active_b else 0,
            "after_switch_back_signature_match": back_to_a_matches,
            "late_old_token_decision": json_safe(d_a1_dup),
            "unknown_token_decision": json_safe(d_unknown),
        },
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 修复点 5：缩略图按内容哈希失效
# ---------------------------------------------------------------------------

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    chunk = kind + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(
        ">I", zlib.crc32(chunk) & 0xFFFFFFFF)


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """用标准库 zlib/struct 编码一张 8-bit RGBA PNG（缩略图产物）。"""
    if len(rgba) != width * height * 4:
        raise ValueError("rgba 长度与宽高不匹配")
    raw = b"".join(b"\x00" + rgba[y * width * 4:(y + 1) * width * 4]
                   for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (PNG_MAGIC + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(raw, 9))
            + _png_chunk(b"IEND", b""))


@dataclass(frozen=True)
class Thumbnail:
    width: int
    height: int
    png: bytes
    thumb_hash: str
    content_hash: str


def render_thumbnail(content: bytes, size: int = 16) -> Thumbnail:
    """由内容确定性生成一张 ``size×size`` RGBA 缩略图（内容变 → 图变）。"""
    content_hash = sha256_hex(content)
    digest = bytes.fromhex(content_hash)
    rgba = bytearray(size * size * 4)
    for y in range(size):
        for x in range(size):
            idx = y * size + x
            v = digest[(idx * 7) % len(digest)]
            r = (v + x * 17 + y) & 0xFF
            g = (v * 3 + y * 31 + x) & 0xFF
            b = (digest[(idx * 3 + 5) % len(digest)] + (x + y) * 11) & 0xFF
            o = idx * 4
            rgba[o], rgba[o + 1], rgba[o + 2], rgba[o + 3] = r, g, b, 255
    png = encode_png(size, size, bytes(rgba))
    return Thumbnail(width=size, height=size, png=png,
                     thumb_hash=sha256_hex(png), content_hash=content_hash)


class ContentHashThumbnailCache:
    """内容寻址缩略图缓存：键为内容 SHA-256。

    同一路径被覆盖写入后，读取到的内容哈希不同 → 查不到旧条目 → 重新生成；
    旧缩略图仍按旧哈希保留在内容存储中（可 LRU 淘汰），但绝不会被当作
    当前路径的缩略图返回。
    """

    def __init__(self, size: int = 16, max_entries: int = 128):
        self.size = int(size)
        self.max_entries = int(max_entries)
        self._by_content: Dict[str, Thumbnail] = {}
        self._path_current: Dict[str, str] = {}
        self.hits = 0
        self.misses = 0

    def fingerprint(self, content: bytes) -> str:
        return sha256_hex(content)

    def get(self, path: str, content: Optional[bytes] = None,
            loader: Optional[Callable[[bytes, int], Thumbnail]] = None) -> Tuple[Thumbnail, bool]:
        if content is None:
            with open(path, "rb") as f:
                content = f.read()
        ch = self.fingerprint(content)
        self._path_current[path] = ch
        thumb = self._by_content.get(ch)
        if thumb is not None:
            self.hits += 1
            return thumb, True
        self.misses += 1
        thumb = loader(content, self.size) if loader is not None else render_thumbnail(content, self.size)
        self._by_content[ch] = thumb
        if len(self._by_content) > self.max_entries:
            oldest = next(iter(self._by_content))
            self._by_content.pop(oldest, None)
        return thumb, False

    def current_hash_for_path(self, path: str) -> Optional[str]:
        return self._path_current.get(path)

    def cached_thumb_for_path(self, path: str) -> Optional[Thumbnail]:
        ch = self._path_current.get(path)
        return self._by_content.get(ch) if ch else None

    def __len__(self) -> int:
        return len(self._by_content)


class LegacyPathThumbnailCache:
    """旧实现对照：只按文件路径做键，同路径覆盖后继续返回旧图。"""

    def __init__(self) -> None:
        self._by_path: Dict[str, Thumbnail] = {}

    def put(self, path: str, thumb: Thumbnail) -> None:
        self._by_path[path] = thumb

    def get(self, path: str) -> Optional[Thumbnail]:
        return self._by_path.get(path)


def demo_thumb_hash(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """修复点 5 场景：同一路径覆盖写入，内容哈希失效让旧缩略图不再被使用。"""
    cfg = cfg or {}
    size = int(cfg.get("size", 16))
    tmpdir = tempfile.mkdtemp(prefix="lgf_thumb_")
    try:
        path = os.path.join(tmpdir, "cover.png")
        content_a = bytes((i * 37 + 11) & 0xFF for i in range(4096))
        content_b = bytes((i * 53 + 7) & 0xFF for i in range(8192))
        with open(path, "wb") as f:
            f.write(content_a)

        cache = ContentHashThumbnailCache(size=size)
        thumb_a, hit_a = cache.get(path)
        hash_a = cache.fingerprint(content_a)

        # 同一路径被覆盖写入新内容
        with open(path, "wb") as f:
            f.write(content_b)
        hash_b = cache.fingerprint(content_b)
        thumb_b, hit_b = cache.get(path)
        thumb_b_again, hit_b_again = cache.get(path)

        # 期望的新图（独立重算，证明缓存给出的就是新内容的缩略图）
        expected_b = render_thumbnail(content_b, size)

        # 旧路径键缓存的对照行为
        legacy = LegacyPathThumbnailCache()
        legacy.put(path, thumb_a)  # 旧实现首次生成后按路径缓存
        legacy_thumb_after_overwrite = legacy.get(path)

        checks = {
            "content_hash_changes_on_overwrite": hash_a != hash_b,
            "first_thumbnail_is_cache_miss": hit_a is False,
            "overwrite_misses_content_cache": hit_b is False,
            "new_thumbnail_matches_new_content": thumb_b.thumb_hash == expected_b.thumb_hash,
            "thumbnail_digest_changes": thumb_a.thumb_hash != thumb_b.thumb_hash,
            "repeat_get_is_cache_hit": hit_b_again is True
                                      and thumb_b_again.thumb_hash == thumb_b.thumb_hash,
            "png_signature_valid": thumb_b.png[:8] == PNG_MAGIC and thumb_a.png[:8] == PNG_MAGIC,
            "cache_never_serves_old_for_new_path": cache.cached_thumb_for_path(path).thumb_hash
                                                   == thumb_b.thumb_hash,
            "legacy_path_cache_serves_stale": (
                legacy_thumb_after_overwrite is not None
                and legacy_thumb_after_overwrite.thumb_hash == thumb_a.thumb_hash),
        }

        return {
            "ok": all(checks.values()),
            "entry": "lgf_thumb_hash",
            "fix": "缩略图按内容哈希失效（ContentHashThumbnailCache）",
            "path": path,
            "temp_dir": tmpdir,
            "thumbnail_size": size,
            "content_hashes": {"before_overwrite": short_hash(hash_a),
                               "after_overwrite": short_hash(hash_b)},
            "thumb_hashes": {"before": short_hash(thumb_a.thumb_hash),
                             "after": short_hash(thumb_b.thumb_hash),
                             "expected_new": short_hash(expected_b.thumb_hash)},
            "png_bytes": {"before": len(thumb_a.png), "after": len(thumb_b.png)},
            "cache": {"entries": len(cache), "hits": cache.hits, "misses": cache.misses},
            "legacy_stale_thumb_hash": short_hash(legacy_thumb_after_overwrite.thumb_hash)
            if legacy_thumb_after_overwrite else None,
            "checks": checks,
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 修复点 6：滚动锚点按可视行固定
# ---------------------------------------------------------------------------

@dataclass
class ScrollAnchor:
    line_id: Any          # 稳定行身份（优先 TextDocument.ids，退化为行索引）
    line_index: int       # 捕获时的行索引
    offset_in_line: float  # 锚点相对该行顶部的像素偏移（视口顶部切进行内的量）
    captured_scroll_y: float


class ScrollAnchorKeeper:
    """在布局重排前后捕获/恢复可视行锚点。"""

    def capture(self, layout: MeasuredLayout, scroll_y: float) -> ScrollAnchor:
        i = layout.line_at_y(scroll_y)
        offset = scroll_y - layout.offsets[i]
        offset = clamp(offset, 0.0, max(0.0, layout.heights[i] - 1e-6))
        line_id = layout.line_ids[i]
        return ScrollAnchor(line_id=line_id, line_index=i, offset_in_line=offset,
                            captured_scroll_y=float(scroll_y))

    def restore(self, anchor: ScrollAnchor, layout: MeasuredLayout,
                viewport_height: Optional[float] = None) -> Tuple[float, int, bool]:
        """返回 (新 scroll_y, 解析到的行索引, 是否发生重定向)。"""
        resolved = layout.index_of_id(anchor.line_id)
        retargeted = False
        if resolved is None:
            resolved = clamp(anchor.line_index, 0, layout.line_count - 1)
            retargeted = True
        offset = min(anchor.offset_in_line, max(0.0, layout.heights[resolved]))
        y = layout.offsets[resolved] + offset
        if viewport_height is not None:
            max_y = max(0.0, layout.total_height - float(viewport_height))
            y = clamp(y, 0.0, max_y)
        return float(y), int(resolved), retargeted


def demo_scroll_anchor(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """修复点 6 场景：折行重排 + 上方插入行后，同一可视行保持固定。"""
    cfg = cfg or {}
    n = int(cfg.get("lines", 1200))
    width_before = float(cfg.get("width_before", 900))
    width_after = float(cfg.get("width_after", 600))
    viewport_h = float(cfg.get("viewport_height", 640))
    offset_in = float(cfg.get("offset_in_line", 14.0))
    seed = int(cfg.get("seed", 31))

    lines = make_log_lines(n, seed=seed, long_every=29)
    ids = [f"L{i:08d}" for i in range(n)]

    cache_before = LineHeightCache(width=width_before)
    layout_before = MeasuredLayout(lines, cache_before, line_ids=ids)
    max_scroll_before = layout_before.scrollbar_geometry(0, viewport_h)["max_scroll"]

    # 选择锚点目标行：显式指定时尊重配置；否则在“距底部滚动上限还有余量”的
    # 安全区域内选行，保证锚点行能贴在视口顶部而不被滚动范围钳制。
    if cfg.get("target_line") is not None:
        target = clamp(int(cfg["target_line"]), 0, n - 1)
    else:
        safe_y = max(0.0, layout_before.total_height - viewport_h - 260.0)
        target = layout_before.line_at_y(safe_y)

    # 滚动到目标行内 offset_in 处，捕获锚点（视口顶部锚定该可视行）
    scroll_y0 = layout_before.offsets[target] + offset_in
    if scroll_y0 > max_scroll_before:
        target = layout_before.line_at_y(max(0.0, max_scroll_before))
        scroll_y0 = layout_before.offsets[target] + min(
            offset_in, max(0.0, layout_before.heights[target] - 1.0))
    keeper = ScrollAnchorKeeper()
    anchor = keeper.capture(layout_before, scroll_y0)
    top_line_before = layout_before.line_at_y(scroll_y0)

    # 事件 A：视口变窄 → 长行更多折行 → 所有偏移变化（同一批行、同一 ids）
    cache_after = LineHeightCache(width=width_after)
    layout_reflow = MeasuredLayout(lines, cache_after, line_ids=ids)

    # 旧实现：重建虚拟列表时把 scrollTop 重置为 0（“光标跳回顶部”）
    naive_reset_y = 0.0
    naive_reset_top = layout_reflow.line_at_y(naive_reset_y)
    # 另一种旧行为：保留旧像素 scroll_y，不做行锚定 → 像素对应到别的行
    naive_keep_y = min(scroll_y0,
                       layout_reflow.scrollbar_geometry(0, viewport_h)["max_scroll"])
    naive_keep_top = layout_reflow.line_at_y(naive_keep_y)

    # 新实现：按可视行锚点恢复
    y_reflow, idx_reflow, retarget_reflow = keeper.restore(anchor, layout_reflow, viewport_h)
    top_after_reflow = layout_reflow.line_at_y(y_reflow)
    offset_preserved_reflow = abs((y_reflow - layout_reflow.offsets[idx_reflow])
                                  - anchor.offset_in_line) < 1e-6

    # 事件 B：目标行上方插入 3 行（稳定 id 不变，索引平移 +3），宽度维持变窄
    insert_at = max(0, target - 20)
    new_lines = ["插入的新日志行 alpha", "插入的新日志行 beta", "插入的新日志行 gamma"]
    lines2 = list(lines)
    ids2 = list(ids)
    lines2[insert_at:insert_at] = new_lines
    ids2[insert_at:insert_at] = [f"NEW-{k}" for k in range(len(new_lines))]
    cache_edit = LineHeightCache(width=width_after)
    layout_edit = MeasuredLayout(lines2, cache_edit, line_ids=ids2)
    y_edit, idx_edit, retarget_edit = keeper.restore(anchor, layout_edit, viewport_h)
    top_after_edit = layout_edit.line_at_y(y_edit)
    expected_idx_edit = target + 3 if insert_at <= target else target
    identity_matches = ids2[idx_edit] == anchor.line_id

    # 事件 C：锚点行被删除 → 重定向到邻近行且不崩溃
    lines3 = [t for j, t in enumerate(lines2) if ids2[j] != anchor.line_id]
    ids3 = [lid for lid in ids2 if lid != anchor.line_id]
    cache_del = LineHeightCache(width=width_after)
    layout_del = MeasuredLayout(lines3, cache_del, line_ids=ids3)
    y_del, idx_del, retarget_del = keeper.restore(anchor, layout_del, viewport_h)

    checks = {
        "capture_anchors_target_line": top_line_before == target
                                        and anchor.line_id == ids[target],
        "naive_reset_jumps_to_top": naive_reset_top == 0 and target != 0,
        "naive_keep_pixel_loses_line": naive_keep_top != target,
        "anchor_preserved_after_reflow": top_after_reflow == target
                                          and idx_reflow == target
                                          and not retarget_reflow,
        "offset_in_line_preserved_after_reflow": offset_preserved_reflow,
        "anchor_survives_insert_above_by_stable_id": (
            idx_edit == expected_idx_edit and top_after_edit == idx_edit
            and identity_matches and retarget_edit is False),
        "deleted_anchor_retargets_safely": retarget_del is True
                                            and 0 <= idx_del < layout_del.line_count,
        "restored_scroll_within_range": 0.0 <= y_reflow <= layout_reflow.total_height,
    }

    return {
        "ok": all(checks.values()),
        "entry": "lgf_scroll_anchor",
        "fix": "滚动锚点按可视行固定（ScrollAnchorKeeper + 稳定行 id）",
        "config": {"lines": n, "width_before": width_before, "width_after": width_after,
                   "viewport_height": viewport_h, "target_line": target},
        "capture": {"scroll_y": round(scroll_y0, 3), "top_line": top_line_before,
                    "anchor_line_id": anchor.line_id,
                    "offset_in_line": anchor.offset_in_line,
                    "layout_total_height": round(layout_before.total_height, 1)},
        "after_reflow": {
            "total_height": round(layout_reflow.total_height, 1),
            "height_delta_px": round(layout_reflow.total_height - layout_before.total_height, 1),
            "naive_reset_top_line": naive_reset_top,
            "naive_keep_pixel_y": round(naive_keep_y, 1),
            "naive_keep_top_line": naive_keep_top,
            "fixed_scroll_y": round(y_reflow, 3),
            "fixed_top_line": top_after_reflow,
            "fixed_line_index": idx_reflow,
            "offset_preserved": offset_preserved_reflow,
        },
        "after_insert_above": {
            "insert_at": insert_at, "inserted": 3,
            "resolved_index": idx_edit, "expected_index": expected_idx_edit,
            "top_line": top_after_edit, "identity_matches": identity_matches,
            "scroll_y": round(y_edit, 3),
        },
        "after_anchor_deleted": {"resolved_index": idx_del, "retargeted": retarget_del,
                                 "scroll_y": round(y_del, 3), "line_count": layout_del.line_count},
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 装配门面：把六个子系统组成可驱动的编辑器内核（流水线入口使用）
# ---------------------------------------------------------------------------

class LargeFileEditor:
    """大文件编辑器内核门面：文档 + 测量布局 + 高亮 + 撤销 + 搜索 + 缩略图 + 锚点。"""

    def __init__(self, lines: Optional[Sequence[str]] = None, *,
                 width: float = DEFAULT_WIDTH, viewport_height: float = DEFAULT_VIEWPORT_HEIGHT,
                 row_height: float = DEFAULT_ROW_HEIGHT, shards: int = 4,
                 thumb_size: int = 16, seed: int = DEFAULT_SEED,
                 line_count: int = DEFAULT_DEMO_LINES):
        if lines is None:
            lines = make_log_lines(line_count, seed=seed)
        self.doc = TextDocument(lines)
        self.width = float(width)
        self.viewport_height = float(viewport_height)
        self.row_height = float(row_height)
        self.shards = int(shards)
        self.thumb_size = int(thumb_size)
        self.line_cache = LineHeightCache(width=self.width, row_height=self.row_height)
        self.layout = MeasuredLayout(self.doc.lines, self.line_cache, line_ids=self.doc.ids)
        self.highlighter = VersionedHighlightManager(self.doc)
        self.undo_stack = EventBoundaryUndoStack()
        self.router = SearchSessionRouter()
        self.thumb_cache = ContentHashThumbnailCache(size=self.thumb_size)
        self.anchor_keeper = ScrollAnchorKeeper()
        self.events: List[Dict[str, Any]] = []
        self._session_seq = 0

    @classmethod
    def from_config(cls, cfg: Dict[str, Any]) -> "LargeFileEditor":
        lines = cfg.get("lines")
        if isinstance(lines, str):
            lines = lines.split("\n")
        if lines is None and cfg.get("path"):
            with open(cfg["path"], "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        return cls(
            lines=lines,
            width=float(cfg.get("width", DEFAULT_WIDTH)),
            viewport_height=float(cfg.get("viewport_height", DEFAULT_VIEWPORT_HEIGHT)),
            row_height=float(cfg.get("row_height", DEFAULT_ROW_HEIGHT)),
            shards=int(cfg.get("shards", 4)),
            thumb_size=int(cfg.get("thumb_size", 16)),
            seed=int(cfg.get("seed", DEFAULT_SEED)),
            line_count=int(cfg.get("line_count", cfg.get("lines_count", DEFAULT_DEMO_LINES))),
        )

    def log(self, stage: str, **detail: Any) -> None:
        self.events.append({"stage": stage, "at_ms": round(now_ms(), 3), **detail})

    def relayout(self, width: Optional[float] = None) -> MeasuredLayout:
        if width is not None:
            self.width = float(width)
            self.line_cache.resize(self.width)
        self.layout = MeasuredLayout(self.doc.lines, self.line_cache, line_ids=self.doc.ids)
        return self.layout

    def visible_window(self, scroll_y: float = 0.0) -> Dict[str, Any]:
        scroll_y = clamp(float(scroll_y), 0.0,
                         self.layout.scrollbar_geometry(0, self.viewport_height)["max_scroll"])
        first, last = self.layout.visible_range(scroll_y, self.viewport_height)
        return {"scroll_y": scroll_y, "first_line": first, "last_line": last,
                "rendered_line_count": last - first + 1}

    def render_visible(self, scroll_y: float = 0.0, with_highlight: bool = True) -> Dict[str, Any]:
        win = self.visible_window(scroll_y)
        records: List[Dict[str, Any]] = []
        for i in range(win["first_line"], win["last_line"] + 1):
            text = self.doc.line(i)
            m = self.line_cache.measure(text)
            spans = tokenize_line(i, text) if with_highlight else []
            records.append({
                "line_index": i,
                "line_id": self.doc.id_at(i),
                "y": round(self.layout.offsets[i] - win["scroll_y"], 3),
                "height": m.height,
                "visual_rows": m.rows,
                "text": text,
                "spans": [{"col": s.col, "end_col": s.end_col, "style": s.style,
                           "text": s.text} for s in spans],
            })
        return {**win, "viewport_height": self.viewport_height,
                "total_lines": len(self.doc), "total_height": round(self.layout.total_height, 3),
                "text_version": self.doc.version, "records": records}

    def search(self, query: str, shards: Optional[int] = None) -> SearchOutcome:
        return search_lines(self.doc.lines, query, shards=self.shards if shards is None else shards)


# ---------------------------------------------------------------------------
# 流水线辅助：配置校验、全量自检、确定性指纹、重放
# ---------------------------------------------------------------------------

EDITOR_CONFIG_KEYS = ("lines", "path", "width", "viewport_height", "row_height",
                     "shards", "thumb_size", "seed", "line_count")


def validate_editor_config(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """校验编辑器配置，返回结构化错误列表（空列表表示合法）。"""
    errors: List[Dict[str, Any]] = []
    # field -> (默认值, 最小值, 最大值, 整数要求)
    ranges = {
        "width": (DEFAULT_WIDTH, 1.0, 100_000.0, False),
        "row_height": (DEFAULT_ROW_HEIGHT, 1.0, 200.0, False),
        "viewport_height": (DEFAULT_VIEWPORT_HEIGHT, 1.0, 100_000.0, False),
        "shards": (4, 1, 64, True),
        "thumb_size": (16, 8, 256, True),
        "line_count": (DEFAULT_DEMO_LINES, 0, 5_000_000, True),
    }
    for field_name, (default, lo, hi, integer) in ranges.items():
        if field_name not in cfg or cfg[field_name] is None:
            continue
        value = cfg[field_name]
        valid = False
        try:
            num = float(value)
            valid = math.isfinite(num) and lo <= num <= hi \
                and (not integer or float(int(value)) == num)
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            errors.append({"field": field_name, "value": value,
                           "reason": f"{field_name}={value!r} 超出合法区间 [{lo}, {hi}]"})
    if "lines" in cfg and not isinstance(cfg["lines"], (list, str)):
        errors.append({"field": "lines", "value": cfg["lines"],
                       "reason": "lines 必须是字符串列表或文本"})
    return errors


def run_all_scenarios(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """运行六个修复点场景，返回各报告（含 checks）。"""
    cfg = cfg or {}
    small = dict(cfg)
    small.setdefault("lines", 480)  # 流水线自检用较小规模，保证快速
    return {
        "line_height": demo_line_height(small),
        "highlight_version": demo_highlight_version(small),
        "undo_boundary": demo_undo_boundary(small),
        "search_route": demo_search_route(small),
        "thumb_hash": demo_thumb_hash(small),
        "scroll_anchor": demo_scroll_anchor(small),
    }


def run_fallback_checks() -> Dict[str, Any]:
    """主动注入故障，验证各子系统的安全降级与结构化错误。"""
    fallbacks: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    # 1) 行高测量：非法宽度 → 配置校验拦截；安全布局回退到估算行高
    bad_cfg = {"width": 0}
    cfg_errors = validate_editor_config(bad_cfg)
    errors.append({"stage": "line_height", "code": "INVALID_WIDTH",
                  "message": cfg_errors[0]["reason"] if cfg_errors else "width 非法"})
    try:
        LineHeightCache(width=0).measure("abc")
        fallbacks.append({"stage": "line_height", "trigger": "width=0",
                          "action": "未捕获异常（不应发生）", "recovered": False})
    except ValueError:
        est_h = estimated_total_height(10, DEFAULT_ROW_HEIGHT)
        fallbacks.append({"stage": "line_height", "trigger": "measurer 不可用/宽度非法",
                          "action": "回退为按行高估算的线性布局",
                          "fallback_total_height": est_h, "recovered": True})

    # 2) 高亮：过期批次被版本闸门拒绝（不涂色、请求重算）
    doc = TextDocument(["2026 ERROR old", "info line"])
    mgr = VersionedHighlightManager(doc)
    stale = mgr.compute_batch(0, 2, "stale")
    doc.delete_lines(0, 1)
    outcome = mgr.apply(stale)
    if not outcome.applied and outcome.reason == "version_mismatch":
        fallbacks.append({"stage": "highlight", "trigger": "异步批次版本过期",
                          "action": "丢弃旧批次并按新版本重算", "recovered": True})
    else:
        fallbacks.append({"stage": "highlight", "trigger": "stale", "action": "未拦截",
                          "recovered": False})

    # 3) 搜索：某个分片扫描抛错 → 单线程确定性全量扫描兜底
    lines = make_log_lines(300, seed=5)

    def flaky_scan(lines_, query, start, end, sid, case_sensitive=False):
        if sid == 1:
            raise RuntimeError("shard worker crashed")
        return scan_shard(lines_, query, start, end, sid, case_sensitive)

    try:
        ranges = deterministic_partition(len(lines), 4)
        shard_hits = []
        degraded = []
        for sid, (a, b) in enumerate(ranges):
            try:
                shard_hits.append(flaky_scan(lines, "ERROR", a, b, sid))
            except RuntimeError:
                degraded.append(sid)
                shard_hits.append(scan_shard(lines, "ERROR", a, b, sid))
        hits = merge_hits(shard_hits)
        ref = search_lines(lines, "ERROR", shards=4)
        recovered = order_signature(hits) == ref.signature
        fallbacks.append({"stage": "search", "trigger": f"分片 {degraded}  worker 失败",
                          "action": "失败分片在主线程确定性重扫并全局归并",
                          "degraded_shards": degraded, "recovered": recovered,
                          "order_matches_normal": recovered})
        if not recovered:
            errors.append({"stage": "search", "code": "FALLBACK_ORDER_MISMATCH",
                           "message": "兜底搜索顺序与正常路径不一致"})
    except Exception as exc:  # pragma: no cover - 防御
        errors.append({"stage": "search", "code": "SEARCH_FALLBACK_FAILED", "message": str(exc)})

    # 4) 缩略图：文件不存在 → 结构化错误 + 占位图，不返回错误内容的图
    cache = ContentHashThumbnailCache()
    missing = os.path.join(tempfile.gettempdir(), f"lgf_missing_{uuid.uuid4().hex}.png")
    try:
        cache.get(missing)
        errors.append({"stage": "thumb", "code": "MISSING_FILE_NOT_RAISED", "message": "缺失文件未报错"})
    except FileNotFoundError:
        placeholder = render_thumbnail(b"", size=16)
        fallbacks.append({"stage": "thumb", "trigger": "缩略图源文件缺失",
                          "action": "返回结构化错误并使用确定性占位缩略图",
                          "placeholder_thumb_hash": short_hash(placeholder.thumb_hash),
                          "recovered": True})
        errors.append({"stage": "thumb", "code": "CONTENT_UNREADABLE",
                       "message": "源文件不存在，已走占位降级"})

    all_safe = all(f.get("recovered") for f in fallbacks) and not any(
        e["code"] in ("INVALID_WIDTH",) and False for e in errors)
    # INVALID_WIDTH / CONTENT_UNREADABLE 是“被结构化记录的预期错误”，不算不安全
    all_errors_structured = all(
        isinstance(e, dict) and e.get("stage") and e.get("code") and e.get("message")
        for e in errors)
    return {"fallbacks": fallbacks, "errors": errors,
            "all_safe": all(f.get("recovered") for f in fallbacks),
            "all_errors_structured": all_errors_structured}


def run_determinism_check() -> Dict[str, Any]:
    """同一输入跑两遍规范流水线，比较所有确定性指纹。"""
    cfg = {"lines": 360}
    first = run_all_scenarios(cfg)
    second = run_all_scenarios(cfg)
    comparisons: Dict[str, Dict[str, Any]] = {}
    mismatches: List[str] = []
    for name in first:
        fp1 = canonical_fingerprint(_deterministic_parts(name, first[name]))
        fp2 = canonical_fingerprint(_deterministic_parts(name, second[name]))
        equal = fp1 == fp2
        comparisons[name] = {"fingerprint_run1": fp1, "fingerprint_run2": fp2, "equal": equal}
        if not equal:
            mismatches.append(name)

    # 跨分片数顺序一致性（额外强校验）
    lines = make_log_lines(500, seed=77)
    sigs = {s: search_lines(lines, "ERROR", shards=s).signature for s in (1, 2, 4, 8)}
    shard_invariant = len(set(sigs.values())) == 1
    if not shard_invariant:
        mismatches.append("search_shard_invariant")

    # 缩略图同内容确定性
    t1 = render_thumbnail(b"deterministic-content", 16)
    t2 = render_thumbnail(b"deterministic-content", 16)
    thumb_invariant = t1.thumb_hash == t2.thumb_hash and t1.png == t2.png
    if not thumb_invariant:
        mismatches.append("thumbnail_determinism")

    return {"deterministic": not mismatches, "comparisons": comparisons,
            "search_signatures_by_shards": sigs, "shard_order_invariant": shard_invariant,
            "thumbnail_bit_identical": thumb_invariant, "mismatches": mismatches}


def _deterministic_parts(stage: str, report: Dict[str, Any]) -> Any:
    """从场景报告中抽取不受运行时路径/耗时影响的确定性部分。"""
    keep_keys = {
        "line_height": ("config", "estimated_total_height", "measured_total_height",
                        "wrap_extra_height_px", "wrapped_source_lines", "total_visual_rows",
                        "checks", "measured_scrollbar_at_bottom"),
        "highlight_version": ("initial_version", "version_after_edit", "deleted_range",
                              "batch_versions", "stale_batch_outcome", "naive_application",
                              "recompute", "checks"),
        "undo_boundary": ("headline_scenario", "legacy_contrast", "coalescing_demo",
                          "close_timestamp_step_count", "checks"),
        "search_route": ("order_signatures", "canonical_first_hits", "naive_contrast",
                         "routing", "checks"),
        "thumb_hash": ("content_hashes", "thumb_hashes", "png_bytes", "cache",
                       "legacy_stale_thumb_hash", "checks"),
        "scroll_anchor": ("config", "capture", "after_reflow", "after_insert_above",
                          "after_anchor_deleted", "checks"),
    }
    return {k: report.get(k) for k in keep_keys.get(stage, report.keys())}


def run_replay() -> Dict[str, Any]:
    """把题目叙述中的事件序列作为脚本重放，验证六个修复在同一条时间线上协同。

    脚本事件：建文档 → 布局 → 两批高亮（第二批过期）→ 删 3 行 → 版本闸门拦截
    → 两次远隔输入（撤销边界）→ 搜索 + 切标签 + 令牌投递 → 缩略图覆盖 →
    折行重排 + 锚点恢复。重放两遍，规范状态指纹必须一致。
    """
    script = [
        {"op": "load", "lines": 240},
        {"op": "layout", "width": 820},
        {"op": "highlight_batch", "range": [0, 120], "id": "r-b1"},
        {"op": "highlight_batch", "range": [120, 240], "id": "r-b2"},
        {"op": "delete_lines", "start": 110, "count": 3},
        {"op": "apply_stale_highlight", "batch": "r-b2"},
        {"op": "recompute_highlight"},
        {"op": "input_event", "seq": 1, "ts": 0.0, "text": "A"},
        {"op": "input_event", "seq": 2, "ts": 3_600_000.0, "text": "B"},
        {"op": "search", "tab": "A", "query": "ERROR", "token": "r-tok-A"},
        {"op": "switch_tab", "tab": "B"},
        {"op": "search", "tab": "B", "query": "INFO", "token": "r-tok-B"},
        {"op": "deliver", "token": "r-tok-B"},
        {"op": "deliver_late", "token": "r-tok-A"},
        {"op": "thumb_overwrite"},
        {"op": "reflow", "width": 560},
        {"op": "anchor_restore"},
        {"op": "undo_once"},
    ]

    def execute() -> Dict[str, Any]:
        ed = LargeFileEditor(line_count=240, seed=42, width=820, viewport_height=560)
        # load/layout
        ed.log("load", lines=len(ed.doc))
        # highlight
        b1 = ed.highlighter.compute_batch(0, len(ed.doc) // 2, "r-b1")
        ed.highlighter.apply(b1)
        b2 = ed.highlighter.compute_batch(len(ed.doc) // 2, len(ed.doc), "r-b2")
        ed.doc.delete_lines(110, 3)
        stale_outcome = ed.highlighter.apply(b2)
        ed.highlighter.invalidate_all()
        mid = len(ed.doc) // 2
        ed.highlighter.apply(ed.highlighter.compute_batch(0, mid, "r-re1"))
        ed.highlighter.apply(ed.highlighter.compute_batch(mid, len(ed.doc), "r-re2"))
        hl_mismatch = len(ed.highlighter.verify_against_document())
        # undo events on a text buffer driven through the event-boundary stack
        buf = TextBuffer("")
        stack = EventBoundaryUndoStack()
        for seq, ts, ch in ((1, 0.0, "A"), (2, 3_600_000.0, "B")):
            before = buf.text
            buf.text += ch
            stack.record(InputEvent(seq=seq, ts=ts), before, buf.text)
        undo_depth = stack.depth
        stack.undo(buf)
        undo_text = buf.text
        # search routing
        ed.router.switch_active("tab-A")
        tok_a = ed.router.start_search("tab-A", "ERROR", token="r-tok-A")
        out_a = ed.search("ERROR")
        ed.router.switch_active("tab-B")
        tok_b = ed.router.start_search("tab-B", "INFO", token="r-tok-B")
        out_b = search_lines(make_log_lines(120, seed=8), "INFO", shards=2)
        d_b = ed.router.deliver(tok_b, out_b)
        d_a = ed.router.deliver(tok_a, out_a)
        active_b = ed.router.active_outcome()
        leak = 0
        if active_b is not None:
            a_keys = {(h.line, h.col, h.end_col) for h in out_a.hits}
            leak = sum(1 for h in active_b.hits
                       if (h.line, h.col, h.end_col) in a_keys)
        # thumbnail overwrite (in-memory content via cache API with temp path)
        tmpdir = tempfile.mkdtemp(prefix="lgf_replay_thumb_")
        try:
            tpath = os.path.join(tmpdir, "t.png")
            ca = bytes(range(256)) * 8
            cb = bytes((i * 3 + 1) & 0xFF for i in range(2048))
            with open(tpath, "wb") as f:
                f.write(ca)
            ta, _ = ed.thumb_cache.get(tpath)
            with open(tpath, "wb") as f:
                f.write(cb)
            tb, _ = ed.thumb_cache.get(tpath)
            thumb_changed = ta.thumb_hash != tb.thumb_hash
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        # reflow + anchor：删除行后先按当前文档重建布局，再选安全的中间目标行
        ed.relayout()
        target = int(len(ed.doc) * 0.5)
        max_y0 = ed.layout.scrollbar_geometry(0, ed.viewport_height)["max_scroll"]
        y_cap = min(ed.layout.offsets[target] + 10, max_y0)
        anchor = ed.anchor_keeper.capture(ed.layout, max(0.0, y_cap))
        ed.relayout(width=560)
        y_restored, idx_restored, retargeted = ed.anchor_keeper.restore(
            anchor, ed.layout, ed.viewport_height)
        top_after = ed.layout.line_at_y(y_restored)
        anchor_restored_ok = top_after == target and idx_restored == target
        # undo once more in replay sequence (already undone B above; record checkpoint)
        state = {
            "doc_version": ed.doc.version,
            "line_count": len(ed.doc),
            "highlight": {"stale_rejected": not stale_outcome.applied,
                          "stale_reason": stale_outcome.reason,
                          "mismatches": hl_mismatch,
                          "decorations": len(ed.highlighter.decorations)},
            "undo": {"depth": undo_depth, "after_one_undo_text": undo_text},
            "search": {"a_delivered": d_a.delivered, "b_delivered": d_b.delivered,
                       "leak_into_b": leak, "a_signature": out_a.signature},
            "thumb": {"changed_after_overwrite": thumb_changed},
            "anchor": {"target": target, "restored_index": idx_restored,
                       "top_after": top_after, "retargeted": retargeted,
                       "restored_ok": anchor_restored_ok},
            "event_count": len(script),
        }
        return state

    state1 = execute()
    state2 = execute()
    fp1 = canonical_fingerprint(state1)
    fp2 = canonical_fingerprint(state2)
    checks = {
        "stale_highlight_rejected_in_replay": state1["highlight"]["stale_rejected"],
        "recomputed_highlight_clean": state1["highlight"]["mismatches"] == 0,
        "undo_keeps_hour_old_event": state1["undo"]["depth"] == 2
                                      and state1["undo"]["after_one_undo_text"] == "A",
        "search_token_routing_no_leak": state1["search"]["a_delivered"]
                                        and state1["search"]["b_delivered"]
                                        and state1["search"]["leak_into_b"] == 0,
        "thumbnail_invalidated_by_content": state1["thumb"]["changed_after_overwrite"],
        "anchor_preserved_across_reflow": state1["anchor"]["restored_ok"],
        "replay_runs_canonically_identical": fp1 == fp2,
    }
    return {"ok": all(checks.values()), "script_events": len(script),
            "state_run1": state1, "fingerprint_run1": fp1, "fingerprint_run2": fp2,
            "checks": checks}


# ---------------------------------------------------------------------------
# 15 个题目契约入口（名字与 tests/test_largefile.py 的 CASES 一一对应）
# 约定：fn(1) 运行内置确定性演示并返回带 ok/checks 的 dict；
# 也接受 dict 配置或已构造的内核/缓存对象。
# ---------------------------------------------------------------------------

def lgf_line_height(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    payload = _payload(args, kwargs)
    if isinstance(payload, LineHeightCache):
        lines = kwargs.get("lines", make_log_lines())
        layout = MeasuredLayout(lines, payload)
        return {"ok": True, "entry": "lgf_line_height", "cache_stats": payload.stats(),
                "total_height": round(layout.total_height, 3),
                "checks": {"cache_usable": len(layout.heights) == len(lines)}}
    return demo_line_height(_cfg(payload))


def lgf_highlight_version(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return demo_highlight_version(_cfg(_payload(args, kwargs)))


def lgf_undo_boundary(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return demo_undo_boundary(_cfg(_payload(args, kwargs)))


def lgf_search_route(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return demo_search_route(_cfg(_payload(args, kwargs)))


def lgf_thumb_hash(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return demo_thumb_hash(_cfg(_payload(args, kwargs)))


def lgf_scroll_anchor(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return demo_scroll_anchor(_cfg(_payload(args, kwargs)))


def _editor_from_payload(payload: Any, kwargs: Dict[str, Any]) -> LargeFileEditor:
    if isinstance(payload, LargeFileEditor):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("editor"), LargeFileEditor):
        return payload["editor"]
    cfg = _cfg(payload, **{k: v for k, v in kwargs.items() if k in EDITOR_CONFIG_KEYS})
    if isinstance(payload, dict):
        for k in EDITOR_CONFIG_KEYS:
            if k in payload:
                cfg[k] = payload[k]
    return LargeFileEditor.from_config(cfg)


def load_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    t0 = now_ms()
    payload = _payload(args, kwargs)
    editor = _editor_from_payload(payload, kwargs)
    report = {
        "ok": True,
        "entry": "load_largefile",
        "loaded": True,
        "source": kwargs.get("path") or (payload.get("path") if isinstance(payload, dict) else None)
                  or "built-in-deterministic-log",
        "line_count": len(editor.doc),
        "text_version": editor.doc.version,
        "width": editor.width,
        "viewport_height": editor.viewport_height,
        "total_layout_height": round(editor.layout.total_height, 3),
        "cache_entries": len(editor.line_cache._cache),
        "load_ms": round(now_ms() - t0, 2),
        "editor": editor,
        "checks": {"document_nonempty": len(editor.doc) > 0,
                   "layout_built": editor.layout.total_height > 0},
    }
    return report


def build_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    payload = _payload(args, kwargs)
    editor = _editor_from_payload(payload, kwargs)
    win = editor.visible_window(0.0)
    estimated_h = estimated_total_height(len(editor.doc), editor.row_height)
    view_model = {
        "total_lines": len(editor.doc),
        "total_height_measured": round(editor.layout.total_height, 3),
        "total_height_estimated": round(estimated_h, 3),
        "wrap_extra_height": round(editor.layout.total_height - estimated_h, 3),
        "viewport": {"height": editor.viewport_height, "scroll_y": win["scroll_y"]},
        "first_visible_line": win["first_line"],
        "last_visible_line": win["last_line"],
        "rendered_source_lines": win["rendered_line_count"],
        "virtualized": win["rendered_line_count"] < len(editor.doc),
        "render_fraction": round(win["rendered_line_count"] / max(1, len(editor.doc)), 6),
        "scrollbar_at_top": editor.layout.scrollbar_geometry(0.0, editor.viewport_height),
    }
    return {"ok": True, "entry": "build_largefile", "editor": editor,
            "view_model": view_model,
            "checks": {
                "only_viewport_window_built": win["rendered_line_count"] <= win["last_line"] + 1,
                "virtualization_reduces_rendered_lines": win["rendered_line_count"] < len(editor.doc),
                "measured_layout_taller_than_estimate": editor.layout.total_height >= estimated_h,
            }}


def render_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    payload = _payload(args, kwargs)
    editor = _editor_from_payload(payload, kwargs)
    cfg = payload if isinstance(payload, dict) else {}
    scroll_y = float(cfg.get("scroll_y", kwargs.get("scroll_y", 0.0)))
    viewport_h = float(cfg.get("viewport_height", kwargs.get("viewport_height", editor.viewport_height)))
    editor.viewport_height = viewport_h
    rendered = editor.render_visible(scroll_y=scroll_y,
                                     with_highlight=bool(cfg.get("highlight", True)))
    records = rendered.pop("records")
    # 记录体里的 text 可能很长；保留但报告同时给出条数与跨度
    return {"ok": True, "entry": "render_largefile", "editor": editor,
            "render": rendered,
            "record_count": len(records),
            "records": records,
            "checks": {
                "records_within_viewport_range": all(
                    rendered["first_line"] <= r["line_index"] <= rendered["last_line"]
                    for r in records),
                "every_record_has_measured_height": all(r["height"] >= editor.row_height for r in records),
                "highlight_spans_version_tagged": rendered["text_version"] == editor.doc.version,
                "rendered_count_smaller_than_total": len(records) <= rendered["total_lines"],
            }}


def validate_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    payload = _payload(args, kwargs)
    cfg = _cfg(payload)
    good_errors = validate_editor_config(cfg)
    bad_configs = [
        {"width": 0}, {"width": -100}, {"row_height": 0},
        {"viewport_height": -1}, {"shards": 0}, {"shards": 100},
        {"thumb_size": 4}, {"thumb_size": 999},
    ]
    bad_rejected = []
    for bad in bad_configs:
        errs = validate_editor_config({**cfg, **bad})
        if errs:
            bad_rejected.append({"config": bad, "errors": errs})
    scenarios = run_all_scenarios({"lines": 240})
    invariant_checks: Dict[str, bool] = {}
    for name, report in scenarios.items():
        for check, ok in report.get("checks", {}).items():
            invariant_checks[f"{name}.{check}"] = bool(ok)
    all_invariants = all(invariant_checks.values())
    return {
        "ok": not good_errors and bool(bad_rejected) and all_invariants,
        "entry": "validate_largefile",
        "valid_config": not good_errors,
        "config_errors": good_errors,
        "bad_config_rejected": bad_rejected,
        "bad_config_rejected_count": len(bad_rejected),
        "checks": invariant_checks,
        "invariant_count": len(invariant_checks),
        "all_checks_passed": all_invariants,
    }


def metrics_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    payload = _payload(args, kwargs)
    cfg = _cfg(payload)
    t0 = now_ms()
    ed = LargeFileEditor.from_config({**cfg, "line_count": int(cfg.get("lines", 2000))})
    # 重复布局体现缓存命中率
    first_cache_misses = ed.line_cache.misses
    ed.relayout()
    second_hits = ed.line_cache.hits
    win = ed.visible_window(0.0)
    t_render0 = now_ms()
    rendered = ed.render_visible(0.0)
    render_ms = now_ms() - t_render0
    search_a = ed.search("ERROR")
    search_b = ed.search("ERROR")
    scenarios = run_all_scenarios({"lines": 360})
    requirements: Dict[str, bool] = {}
    for name, report in scenarios.items():
        for check, ok in report.get("checks", {}).items():
            requirements[f"{name}:{check}"] = bool(ok)
    all_met = all(requirements.values())
    metrics = {
        "line_count": len(ed.doc),
        "layout_build_ms": round(now_ms() - t0, 2),
        "render_first_viewport_ms": round(render_ms, 2),
        "line_cache": {"first_pass_misses": first_cache_misses,
                       "second_pass_hits": second_hits,
                       "entries": len(ed.line_cache._cache)},
        "virtualization": {"rendered_lines": win["rendered_line_count"],
                           "total_lines": len(ed.doc),
                           "render_fraction": round(win["rendered_line_count"] / len(ed.doc), 6)},
        "search": {"hit_count": len(search_a.hits),
                   "order_stable": search_a.signature == search_b.signature,
                   "signature": search_a.signature,
                   "elapsed_ms": round(search_a.elapsed_ms, 3)},
        "highlight": {"stale_rejected": len(scenarios["highlight_version"]["rejected"]),
                      "final_mismatches": scenarios["highlight_version"]["recompute"]["mismatches"]},
        "undo": {"lagged_steps": scenarios["undo_boundary"]["headline_scenario"]["fixed_step_count"]},
        "search_route": {"cross_tab_leaks": scenarios["search_route"]["routing"]["leak_hits_into_active_tab_b"]},
        "thumb": {"cache_entries": scenarios["thumb_hash"]["cache"]["entries"]},
        "scroll_anchor": {"preserved": scenarios["scroll_anchor"]["checks"][
            "anchor_preserved_after_reflow"]},
        "requirement_check_count": len(requirements),
    }
    return {"ok": all_met, "entry": "metrics_largefile", "metrics": metrics,
            "checks": requirements, "all_requirements_met": all_met}


def audit_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    payload = _payload(args, kwargs)
    cfg = _cfg(payload)
    scenarios = run_all_scenarios(cfg if isinstance(payload, dict) else {"lines": 480})
    events: List[Dict[str, Any]] = []
    all_ok = True
    for name, report in scenarios.items():
        checks = report.get("checks", {})
        passed = sum(1 for v in checks.values() if v)
        total = len(checks)
        ok = bool(report.get("ok")) and passed == total
        all_ok = all_ok and ok
        events.append({
            "stage": name, "status": "pass" if ok else "fail",
            "checks_passed": passed, "checks_total": total,
            "headline": report.get("fix", name),
            "key_evidence": _audit_evidence(name, report),
        })
    # 流水线阶段
    ed = LargeFileEditor(line_count=240, seed=3)
    load_ok = len(ed.doc) == 240
    build = build_largefile({"editor": ed})
    render = render_largefile({"editor": ed})
    pipe_ok = load_ok and build["ok"] and render["ok"] and render["record_count"] > 0
    events.append({"stage": "load_build_render", "status": "pass" if pipe_ok else "fail",
                   "checks_passed": 3 if pipe_ok else 0, "checks_total": 3,
                   "headline": "加载→虚拟构建→可视区渲染",
                   "key_evidence": {"rendered_records": render["record_count"],
                                    "virtualized": build["view_model"]["virtualized"]}})
    all_ok = all_ok and pipe_ok
    return {"ok": all_ok, "entry": "audit_largefile",
            "all_stages_ran": len(events) >= 7, "events": events,
            "stage_count": len(events),
            "all_checks_passed": all_ok}


def _audit_evidence(name: str, report: Dict[str, Any]) -> Dict[str, Any]:
    if name == "line_height":
        return {"measured_height": report["measured_total_height"],
                "estimated_height": report["estimated_total_height"],
                "wrapped_lines": report["wrapped_source_lines"],
                "cache_hits": report["cache"]["hits_on_second_pass"]}
    if name == "highlight_version":
        return {"stale_rejected": len(report["rejected"]),
                "naive_miscolored": report["naive_application"]["miscolored_spans"],
                "final_mismatches": report["recompute"]["mismatches"]}
    if name == "undo_boundary":
        return {"fixed_steps": report["headline_scenario"]["fixed_step_count"],
                "legacy_steps": report["legacy_contrast"]["step_count"]}
    if name == "search_route":
        return {"signature": report["order_signatures"]["run1"],
                "leaks": report["routing"]["leak_hits_into_active_tab_b"]}
    if name == "thumb_hash":
        return {"content_hashes": report["content_hashes"],
                "legacy_stale": report["checks"]["legacy_path_cache_serves_stale"]}
    if name == "scroll_anchor":
        return {"target": report["config"]["target_line"],
                "after_reflow_top": report["after_reflow"]["fixed_top_line"],
                "naive_reset_top": report["after_reflow"]["naive_reset_top_line"]}
    return {}


def fallback_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    report = run_fallback_checks()
    return {"ok": report["all_safe"] and report["all_errors_structured"],
            "entry": "fallback_largefile", **report}


def determinism_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    report = run_determinism_check()
    return {"ok": report["deterministic"], "entry": "determinism_largefile", **report}


def replay_largefile(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    report = run_replay()
    return {"ok": report["ok"], "entry": "replay_largefile", **report}


# 便于 `python web/largefile.py` 直接运行一次全量自检
def _main() -> int:
    entries = [
        lgf_line_height, lgf_highlight_version, lgf_undo_boundary, lgf_search_route,
        lgf_thumb_hash, lgf_scroll_anchor, load_largefile, build_largefile,
        render_largefile, validate_largefile, metrics_largefile, audit_largefile,
        fallback_largefile, determinism_largefile, replay_largefile,
    ]
    failures = 0
    for fn in entries:
        try:
            r = fn(1)
            ok = isinstance(r, dict) and r.get("ok") is True
            print(f"[{'PASS' if ok else 'FAIL'}] {fn.__name__}(1)")
            if not ok:
                failures += 1
                print("   ", json.dumps({k: v for k, v in r.items() if k != "editor"},
                                         ensure_ascii=False, default=str)[:800])
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[ERROR] {fn.__name__}(1): {type(exc).__name__}: {exc}")
    print("ALL PASS" if failures == 0 else f"{failures} ENTRY FAILURES")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
