#!/usr/bin/env python3
"""pairwise-editor-largefile-highlight 六项修复行为自检。

用法：
    python smoke_largefile.py            # 15 个入口 + 六组不变量（秒级）
    python smoke_largefile.py --scale    # 额外跑 40 万行规模基准（约 10 秒）

退出码 0 表示全部通过，非 0 表示有不变量失败。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import web.largefile as mod  # noqa: E402

ENTRIES = [
    "lgf_line_height", "lgf_highlight_version", "lgf_undo_boundary",
    "lgf_search_route", "lgf_thumb_hash", "lgf_scroll_anchor",
    "load_largefile", "build_largefile", "render_largefile",
    "validate_largefile", "metrics_largefile", "audit_largefile",
    "fallback_largefile", "determinism_largefile", "replay_largefile",
]

SCENARIOS = [
    ("1. 行高按实际测量缓存", mod.demo_line_height),
    ("2. 高亮按文本版本号校验", mod.demo_highlight_version),
    ("3. 撤销按输入事件边界切分", mod.demo_undo_boundary),
    ("4. 搜索按会话令牌路由", mod.demo_search_route),
    ("5. 缩略图按内容哈希失效", mod.demo_thumb_hash),
    ("6. 滚动锚点按可视行固定", mod.demo_scroll_anchor),
]


def main() -> int:
    failures = 0
    print("=" * 72)
    print("入口契约：15 个 fn(1) 必须返回 ok=True 的 dict")
    print("=" * 72)
    for name in ENTRIES:
        t0 = time.perf_counter()
        try:
            r = getattr(mod, name)(1)
            ok = isinstance(r, dict) and r.get("ok") is True
        except Exception as exc:  # noqa: BLE001
            ok = False
            r = {"error": f"{type(exc).__name__}: {exc}"}
        dt = (time.perf_counter() - t0) * 1000
        print(f"[{'PASS' if ok else 'FAIL'}] {name:28s} {dt:8.1f}ms")
        if not ok:
            failures += 1
            print("       ->", str(r)[:500])

    print()
    print("=" * 72)
    print("六项修复的关键不变量")
    print("=" * 72)
    for title, fn in SCENARIOS:
        report = fn({})
        checks = report.get("checks", {})
        bad = [k for k, v in checks.items() if not v]
        status = "PASS" if report.get("ok") and not bad else "FAIL"
        print(f"[{status}] {title}  ({len(checks) - len(bad)}/{len(checks)} 不变量)")
        for key, value in checks.items():
            if not value:
                print(f"        ✗ {key} = {value}")
                failures += 1
        # 打印每条修复最有说服力的对照证据
        if title.startswith("1"):
            print(f"        估算总高={report['estimated_total_height']}px  "
                  f"实测总高={report['measured_total_height']}px  "
                  f"折行行数={report['wrapped_source_lines']}  "
                  f"二次布局缓存命中={report['cache']['hits_on_second_pass']}")
        elif title.startswith("2"):
            print(f"        过期批次被拒={len(report['rejected'])}  "
                  f"旧实现错色区间={report['naive_application']['miscolored_spans']}  "
                  f"重算后错色={report['recompute']['mismatches']}")
        elif title.startswith("3"):
            print(f"        远隔输入固定栈步数={report['headline_scenario']['fixed_step_count']}  "
                  f"旧时间戳栈步数={report['legacy_contrast']['step_count']}  "
                  f"旧栈一次撤销抹掉两事件={report['legacy_contrast']['wiped_both']}")
        elif title.startswith("4"):
            print(f"        顺序签名={report['order_signatures']['run1']} "
                  f"(重复/8分片/乱序完成一致)  跨标签泄漏={report['routing']['leak_hits_into_active_tab_b']}")
        elif title.startswith("5"):
            print(f"        内容哈希 {report['content_hashes']['before_overwrite']} -> "
                  f"{report['content_hashes']['after_overwrite']}  "
                  f"旧路径缓存仍给旧图={report['checks']['legacy_path_cache_serves_stale']}")
        elif title.startswith("6"):
            ar = report["after_reflow"]
            print(f"        目标行={report['config']['target_line']}  "
                  f"重排后固定顶行={ar['fixed_top_line']}  "
                  f"旧实现重置顶行={ar['naive_reset_top_line']}  "
                  f"上方插入后解析行={report['after_insert_above']['resolved_index']}")

    if "--scale" in sys.argv:
        print()
        print("=" * 72)
        print("40 万行规模基准")
        print("=" * 72)
        bench = mod._benchmark_line_height_400k()
        for k, v in bench.items():
            print(f"  {k}: {v}")
        lines = mod.make_log_lines(400_000, seed=12345)
        t0 = time.perf_counter()
        sr = mod.search_lines(lines, "ERROR", shards=4)
        print(f"  search 400k: hits={len(sr.hits)} order_sig={sr.signature} "
              f"elapsed={(time.perf_counter()-t0)*1000:.0f}ms")
        if not (bench["thumb_bottom_at_end"] and bench["cache_hits_second_pass"] == 400_000):
            failures += 1

    print()
    if failures == 0:
        print("ALL PASS —— 六项修复不变量与 15 个入口全部通过")
        return 0
    print(f"{failures} 项失败")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
