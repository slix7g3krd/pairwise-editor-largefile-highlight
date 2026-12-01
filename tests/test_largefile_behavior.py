"""web.largefile 六大修复点与 15 个入口的行为测试。

运行：python -m pytest -q
（仓库自带的 tests/test_largefile.py 是 15 个 fn(1) 契约冒烟，本文件补充
真实语义不变量；两者都应全部通过。）
"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import web.largefile as mod  # noqa: E402

ENTRY_NAMES = [
    "lgf_line_height", "lgf_highlight_version", "lgf_undo_boundary",
    "lgf_search_route", "lgf_thumb_hash", "lgf_scroll_anchor",
    "load_largefile", "build_largefile", "render_largefile",
    "validate_largefile", "metrics_largefile", "audit_largefile",
    "fallback_largefile", "determinism_largefile", "replay_largefile",
]

CORE_SCENARIOS = {
    "line_height": mod.demo_line_height,
    "highlight_version": mod.demo_highlight_version,
    "undo_boundary": mod.demo_undo_boundary,
    "search_route": mod.demo_search_route,
    "thumb_hash": mod.demo_thumb_hash,
    "scroll_anchor": mod.demo_scroll_anchor,
}


# ---------------------------------------------------------------------------
# 0. 15 个契约入口 fn(1) 必须返回非 None 的成功 dict
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_all_entries_return_ok_dict_on_one(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict), name
    assert result.get("ok") is True, (name, result.get("error"), result.get("checks"))


@pytest.mark.parametrize("name,fn", list(CORE_SCENARIOS.items()))
def test_six_scenarios_all_invariants_hold(name, fn):
    report = fn({})
    assert report["ok"] is True, (name, [k for k, v in report["checks"].items() if not v])
    assert report["checks"], name


@pytest.mark.parametrize("scale", [240, 480, 1200])
def test_scroll_anchor_holds_across_scales(scale):
    report = mod.demo_scroll_anchor({"lines": scale})
    bad = [k for k, v in report["checks"].items() if not v]
    assert report["ok"] and not bad, (scale, bad)


# ---------------------------------------------------------------------------
# 1. 行高按实际测量缓存
# ---------------------------------------------------------------------------

def test_wrap_rows_ascii_fast_path_and_cjk():
    assert mod.wrap_visual_rows("a" * 10, 80.0, 8.0, 16.0) == 1
    assert mod.wrap_visual_rows("a" * 11, 80.0, 8.0, 16.0) == 2   # 每行 10 个
    assert mod.wrap_visual_rows("中" * 5, 80.0, 8.0, 16.0) == 1   # 5*16=80
    assert mod.wrap_visual_rows("中" * 6, 80.0, 8.0, 16.0) == 2
    assert mod.wrap_visual_rows("", 80.0) == 1
    with pytest.raises(ValueError):
        mod.wrap_visual_rows("x", 0)


def test_line_height_cache_hits_and_resize_invalidation():
    cache = mod.LineHeightCache(width=100.0, row_height=20.0)
    m1 = cache.measure("a" * 12)   # 12 chars * 8 = 96 -> 1 row
    m2 = cache.measure("a" * 12)
    assert m1.rows == 1 and m1.height == 20
    assert m2 is m1 and cache.hits == 1 and cache.misses == 1
    m_long = cache.measure("a" * 30)  # 每行 12 个 -> 3 行
    assert m_long.rows == 3 and m_long.height == 60
    cache.resize(50.0)  # 宽度变化 -> 清空
    assert len(cache._cache) == 0 and cache.misses == 0
    m_new = cache.measure("a" * 12)  # 每行 floor(50/8)=6 -> 2 行
    assert m_new.rows == 2


def test_measured_layout_offsets_and_y_lookup():
    lines = ["short", "x" * 100, ""]
    cache = mod.LineHeightCache(width=80.0, row_height=20.0)
    layout = mod.MeasuredLayout(lines, cache)
    assert layout.heights[0] == 20          # short: 5 chars
    assert layout.rows[1] > 1               # 100 chars wraps
    assert layout.offsets[0] == 0
    assert layout.offsets[1] == layout.heights[0]
    assert layout.offsets[-1] == layout.total_height
    for i in range(len(lines)):
        assert layout.line_at_y(layout.offsets[i]) == i
    assert layout.line_at_y(layout.total_height) == len(lines) - 1
    first, last = layout.visible_range(0, 40)
    assert first == 0 and last >= 0


def test_scrollbar_geometry_reaches_track_end_at_bottom():
    geom = mod.scrollbar_geometry(100_000, 100_000 - 600, 600, track_height=400)
    assert geom["fraction"] == pytest.approx(1.0)
    assert geom["thumb_bottom"] == pytest.approx(400.0, abs=1e-9)
    top = mod.scrollbar_geometry(100_000, 0, 600, 400)
    assert top["thumb_top"] == 0 and top["fraction"] == 0
    # 内容不足一屏时滑块占满轨道
    short = mod.scrollbar_geometry(300, 0, 600, 400)
    assert short["thumb_height"] == 400


def test_demo_line_height_shows_estimate_vs_measured_and_cache():
    r = mod.demo_line_height({"lines": 600})
    assert r["measured_total_height"] > r["estimated_total_height"]
    assert r["wrapped_source_lines"] > 0
    assert r["cache"]["hits_on_second_pass"] >= 600
    assert r["checks"]["bottom_thumb_reaches_track_end"]
    assert r["checks"]["last_line_visible_at_true_bottom"]
    assert r["checks"]["estimate_cannot_reach_real_end"]


def test_400k_scale_layout_and_search():
    bench = mod._benchmark_line_height_400k()
    assert bench["line_count"] == 400_000
    assert bench["measured_total_height"] > bench["estimated_total_height"]
    assert bench["cache_hits_second_pass"] == 400_000
    assert bench["thumb_bottom_at_end"] is True
    assert bench["first_layout_ms"] < 60_000  # 纯 Python 参考实现的宽松上界
    lines = mod.make_log_lines(400_000, seed=12345)
    result = mod.search_lines(lines, "ERROR", shards=4)
    assert len(result.hits) > 100_000
    again = mod.search_lines(lines, "ERROR", shards=8)
    assert result.signature == again.signature


# ---------------------------------------------------------------------------
# 2. 高亮按文本版本号校验
# ---------------------------------------------------------------------------

def test_tokenizer_styles():
    spans = mod.tokenize_line(0, "2026-12-02T09:00:00.000Z ERROR code=42 \"x\"")
    styles = {(s.style, s.text) for s in spans}
    assert any(s.style == "syntax-timestamp" for s in spans)
    assert any(s.style == "syntax-error" and s.text == "ERROR" for s in spans)
    assert any(s.style == "syntax-number" and s.text == "42" for s in spans)
    assert any(s.style == "syntax-string" and s.text == '"x"' for s in spans)


def test_highlight_version_gate_rejects_stale_batch():
    doc = mod.TextDocument(["line zero", "ERROR old", "line two"])
    mgr = mod.VersionedHighlightManager(doc)
    batch = mgr.compute_batch(0, len(doc), "b1")
    assert batch.version == doc.version == 1
    ok = mgr.apply(batch)
    assert ok.applied and ok.applied_spans > 0
    doc.delete_lines(0, 1)  # version -> 2
    stale = mgr.compute_batch(0, 2, "b-stale")  # computed at v2 actually; craft v1 manually
    stale.version = 1
    decision = mgr.apply(stale)
    assert not decision.applied and decision.reason == "version_mismatch"
    assert len(mgr.rejected) == 1
    # 新版本批次正常应用且校验零错色
    fresh = mgr.compute_batch(0, len(doc), "b-fresh")
    assert fresh.version == doc.version
    assert mgr.apply(fresh).applied
    assert mgr.verify_against_document() == []


def test_demo_highlight_reproduces_naive_miscolor_and_guarded_clean():
    r = mod.demo_highlight_version({})
    assert r["checks"]["stale_second_batch_rejected"]
    assert r["checks"]["naive_path_produces_miscolored_spans"]
    assert r["naive_application"]["miscolored_spans"] > 0
    assert r["checks"]["final_highlight_has_zero_mismatch"]
    assert r["recompute"]["mismatches"] == 0


# ---------------------------------------------------------------------------
# 3. 撤销按输入事件边界切分
# ---------------------------------------------------------------------------

def test_undo_events_split_by_boundary_not_timestamp():
    buf = mod.TextBuffer("init\n")
    stack = mod.EventBoundaryUndoStack()
    e1 = mod.InputEvent(seq=1, ts=0.0)
    b = buf.text
    buf.text += "old-work\n"
    stack.record(e1, b, buf.text)
    e2 = mod.InputEvent(seq=2, ts=3_600_000.0)  # 一小时后
    b = buf.text
    buf.text += "new-work\n"
    stack.record(e2, b, buf.text)
    assert stack.depth == 2
    step = stack.undo(buf)
    assert step.event_seq == 2
    assert "old-work" in buf.text and "new-work" not in buf.text
    stack.undo(buf)
    assert buf.text == "init\n"
    # redo 按 LIFO 恢复
    assert stack.redo(buf) is not None and "old-work" in buf.text
    assert stack.redo(buf) is not None and "new-work" in buf.text


def test_undo_coalesce_only_via_explicit_group_and_seal():
    buf = mod.TextBuffer("")
    stack = mod.EventBoundaryUndoStack()
    for k, ch in enumerate("abc"):
        stack.record(mod.InputEvent(seq=k, coalesce_key="run"), buf.text, buf.text + ch)
        buf.text += ch
    assert stack.depth == 1  # 同组连续输入合并
    stack.seal_group()
    stack.record(mod.InputEvent(seq=9, coalesce_key="run"), buf.text, buf.text + "d")
    buf.text += "d"
    assert stack.depth == 2  # 组已闭合，即使 key 相同也新开一步
    stack.undo(buf)
    assert buf.text == "abc"


def test_legacy_timestamp_stack_merges_lagged_batch():
    buf = mod.TextBuffer("start\n")
    legacy = mod.LegacyTimestampUndoStack(window_ms=500)
    legacy.record(1000.0, "start\n", "start\nA", event_id=1)
    legacy.record(1000.0, "start\nA", "start\nAB", event_id=2)  # 同一卡顿 flush 时间戳
    assert len(legacy.steps) == 1
    legacy.undo(buf)
    assert buf.text == "start\n"


def test_demo_undo_invariants():
    r = mod.demo_undo_boundary({})
    bad = [k for k, v in r["checks"].items() if not v]
    assert r["ok"] and not bad, bad


# ---------------------------------------------------------------------------
# 4. 搜索确定性 + 会话令牌路由
# ---------------------------------------------------------------------------

def test_partition_covers_every_line_once():
    for n in (0, 1, 7, 100, 1000):
        for shards in (1, 2, 4, 9):
            ranges = mod.deterministic_partition(n, shards)
            assert sum(b - a for a, b in ranges) == n
            assert [i for a, b in ranges for i in range(a, b)] == list(range(n))


def test_search_order_deterministic_across_runs_shards_and_completion():
    lines = mod.make_log_lines(800, seed=5)
    q = "ERROR"
    a = mod.search_lines(lines, q, shards=4)
    b = mod.search_lines(lines, q, shards=4)
    c = mod.search_lines(lines, q, shards=7)
    d = mod.search_lines(lines, q, shards=4, completion_order=[3, 1, 0, 2])
    assert a.signature == b.signature == c.signature == d.signature
    keys = [(h.line, h.col, h.end_col) for h in a.hits]
    assert keys == sorted(keys)
    assert len(a.hits) == len(c.hits)


def test_naive_random_shard_order_varies():
    lines = mod.make_log_lines(1200, seed=23)
    x = mod.naive_random_shard_search(lines, "ERROR", seed=101)
    y = mod.naive_random_shard_search(lines, "ERROR", seed=202)
    assert x.signature != y.signature  # 旧实现顺序每次跳位


def test_search_router_token_lifecycle_and_tab_isolation():
    router = mod.SearchSessionRouter()
    router.switch_active("tab-A")
    t_a = router.start_search("tab-A", "q", token="tok-A")
    assert router.start_search("tab-A", "q2", token="tok-A2") == "tok-A2"
    # 旧令牌被新搜索取代
    outcome = mod.SearchOutcome("q", [mod.Hit(1, 0, 1, "q")], "sig", [], [1], 0.0)
    decision = router.deliver(t_a, outcome)
    assert not decision.delivered and decision.reason == "superseded_token"
    # 未知令牌
    assert not router.deliver("nope", outcome).delivered
    # tab-B 活动时，tab-A 新令牌的结果只进 A 会话
    router.switch_active("tab-B")
    t_b = router.start_search("tab-B", "q", token="tok-B")
    ob = mod.SearchOutcome("q", [mod.Hit(9, 0, 1, "q")], "sigB", [], [1], 0.0)
    assert router.deliver(t_b, ob).routed_to_active_tab is True
    oa2 = mod.SearchOutcome("q2", [mod.Hit(2, 0, 2, "q2")], "sigA2", [], [1], 0.0)
    d_a = router.deliver("tok-A2", oa2)
    assert d_a.delivered and d_a.tab_id == "tab-A" and d_a.routed_to_active_tab is False
    active_b = router.active_outcome()
    assert active_b is ob  # B 视图不受 A 结果影响
    router.switch_active("tab-A")
    assert router.active_outcome() is oa2


def test_demo_search_route_invariants():
    r = mod.demo_search_route({})
    bad = [k for k, v in r["checks"].items() if not v]
    assert r["ok"] and not bad, bad


# ---------------------------------------------------------------------------
# 5. 缩略图内容哈希失效
# ---------------------------------------------------------------------------

def test_render_thumbnail_deterministic_and_png():
    a = mod.render_thumbnail(b"hello", 16)
    b = mod.render_thumbnail(b"hello", 16)
    c = mod.render_thumbnail(b"world-different", 16)
    assert a.png[:8] == mod.PNG_MAGIC
    assert a.png == b.png and a.thumb_hash == b.thumb_hash
    assert a.thumb_hash != c.thumb_hash and a.content_hash != c.content_hash


def test_thumbnail_cache_invalidates_on_path_overwrite(tmp_path):
    p = tmp_path / "cover.png"
    p.write_bytes(b"content-A" * 100)
    cache = mod.ContentHashThumbnailCache(size=16)
    t1, hit1 = cache.get(str(p))
    assert hit1 is False and t1.content_hash == mod.sha256_hex(b"content-A" * 100)
    p.write_bytes(b"content-B" * 100)  # 同路径覆盖
    t2, hit2 = cache.get(str(p))
    assert hit2 is False and t2.thumb_hash != t1.thumb_hash
    t2b, hit2b = cache.get(str(p))
    assert hit2b is True and t2b.thumb_hash == t2.thumb_hash
    assert cache.cached_thumb_for_path(str(p)).thumb_hash == t2.thumb_hash
    # 旧路径键缓存对照：仍然返回旧图
    legacy = mod.LegacyPathThumbnailCache()
    legacy.put(str(p), t1)
    assert legacy.get(str(p)).thumb_hash == t1.thumb_hash


def test_demo_thumb_hash_invariants():
    r = mod.demo_thumb_hash({})
    bad = [k for k, v in r["checks"].items() if not v]
    assert r["ok"] and not bad, bad


# ---------------------------------------------------------------------------
# 6. 滚动锚点按可视行固定
# ---------------------------------------------------------------------------

def test_anchor_preserved_across_reflow_and_stable_ids():
    lines = mod.make_log_lines(600, seed=31, long_every=29)
    ids = [f"L{i}" for i in range(len(lines))]
    lay1 = mod.MeasuredLayout(lines, mod.LineHeightCache(width=900), line_ids=ids)
    target = 300
    keeper = mod.ScrollAnchorKeeper()
    anchor = keeper.capture(lay1, lay1.offsets[target] + 10)
    assert anchor.line_id == "L300" and anchor.line_index == 300
    lay2 = mod.MeasuredLayout(lines, mod.LineHeightCache(width=560), line_ids=ids)
    y, idx, retargeted = keeper.restore(anchor, lay2, viewport_height=600)
    assert idx == target and not retargeted
    assert lay2.line_at_y(y) == target
    assert abs((y - lay2.offsets[target]) - 10) < 1e-6
    # 上方插入 3 行：稳定 id 解析到新索引
    lines3 = lines[:target - 10] + ["new1", "new2", "new3"] + lines[target - 10:]
    ids3 = ids[:target - 10] + ["N1", "N2", "N3"] + ids[target - 10:]
    lay3 = mod.MeasuredLayout(lines3, mod.LineHeightCache(width=560), line_ids=ids3)
    y3, idx3, ret3 = keeper.restore(anchor, lay3, viewport_height=600)
    assert ids3[idx3] == "L300" and idx3 == target + 3 and not ret3
    assert lay3.line_at_y(y3) == idx3
    # 锚点行被删除：安全重定向
    lines4 = [t for j, t in enumerate(lines3) if ids3[j] != "L300"]
    ids4 = [lid for lid in ids3 if lid != "L300"]
    lay4 = mod.MeasuredLayout(lines4, mod.LineHeightCache(width=560), line_ids=ids4)
    _, idx4, ret4 = keeper.restore(anchor, lay4, viewport_height=600)
    assert ret4 is True and 0 <= idx4 < len(lines4)


def test_demo_scroll_anchor_invariants():
    r = mod.demo_scroll_anchor({})
    bad = [k for k, v in r["checks"].items() if not v]
    assert r["ok"] and not bad, bad


# ---------------------------------------------------------------------------
# 7. 流水线入口与装配
# ---------------------------------------------------------------------------

def test_load_build_render_pipeline():
    loaded = mod.load_largefile(1)
    assert loaded["ok"] and loaded["line_count"] == mod.DEFAULT_DEMO_LINES
    editor = loaded["editor"]
    built = mod.build_largefile({"editor": editor})
    vm = built["view_model"]
    assert vm["virtualized"] is True
    assert vm["rendered_source_lines"] < vm["total_lines"]
    rendered = mod.render_largefile({"editor": editor})
    assert rendered["record_count"] == len(rendered["records"])
    assert all(r["height"] >= editor.row_height for r in rendered["records"])
    assert all(r["spans"] for r in rendered["records"] if any(
        t.style.startswith("syntax-") for t in mod.tokenize_line(r["line_index"], r["text"])))


def test_render_only_visible_window():
    ed = mod.LargeFileEditor(line_count=1000)
    out = ed.render_visible(scroll_y=0.0)
    assert out["first_line"] == 0
    assert out["rendered_line_count"] < 60
    assert len(out["records"]) == out["rendered_line_count"]


def test_validate_rejects_bad_configs_and_runs_invariants():
    r = mod.validate_largefile(1)
    assert r["ok"] is True
    assert r["valid_config"] is True
    assert r["bad_config_rejected_count"] >= 8
    assert r["all_checks_passed"] is True
    assert r["invariant_count"] >= 50


def test_metrics_all_requirements_met():
    r = mod.metrics_largefile(1)
    assert r["ok"] is True and r["all_requirements_met"] is True
    assert r["metrics"]["virtualization"]["rendered_lines"] < 100
    assert r["metrics"]["search"]["order_stable"] is True


def test_audit_runs_all_stages():
    r = mod.audit_largefile(1)
    assert r["ok"] is True
    assert r["all_stages_ran"] is True
    stages = {e["stage"] for e in r["events"]}
    assert {"line_height", "highlight_version", "undo_boundary", "search_route",
            "thumb_hash", "scroll_anchor", "load_build_render"} <= stages
    assert all(e["status"] == "pass" for e in r["events"])


def test_fallback_paths_safe_and_structured():
    r = mod.fallback_largefile(1)
    assert r["ok"] is True
    assert r["all_safe"] is True
    assert r["all_errors_structured"] is True
    stages = {f["stage"] for f in r["fallbacks"]}
    assert {"line_height", "highlight", "search", "thumb"} <= stages
    assert any(f.get("recovered") for f in r["fallbacks"] if f["stage"] == "search")


def test_determinism_double_run():
    r = mod.determinism_largefile(1)
    assert r["ok"] is True and r["deterministic"] is True
    assert r["mismatches"] == []
    assert r["shard_order_invariant"] is True
    assert r["thumbnail_bit_identical"] is True


def test_replay_script_and_rerun_identical():
    r = mod.replay_largefile(1)
    assert r["ok"] is True, [k for k, v in r["checks"].items() if not v]
    assert r["checks"]["replay_runs_canonically_identical"] is True
    assert r["checks"]["stale_highlight_rejected_in_replay"] is True
    assert r["checks"]["search_token_routing_no_leak"] is True
    assert r["fingerprint_run1"] == r["fingerprint_run2"]


def test_validate_editor_config_rules():
    assert mod.validate_editor_config({"width": 800, "shards": 4}) == []
    errors = mod.validate_editor_config({"width": -1, "shards": 0, "thumb_size": 1})
    fields = {e["field"] for e in errors}
    assert {"width", "shards", "thumb_size"} <= fields
