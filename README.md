# pairwise-editor-largefile-highlight

## 领域

应用开发

## 主题

编辑器大文件行高与增量高亮

## 说明

行高按实际测量缓存、高亮按文本版本号校验、撤销按输入事件边界切分。

## 目录

- `web/__init__.py`
- `web/largefile.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_largefile.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 实现与验证

`web/largefile.py` 已实现全部 15 个入口（仅依赖标准库），题目叙述中的六个故障
分别由真实子系统修复，每个 `fn(1)` 都运行确定性自检并返回含 `ok` 与 `checks`
不变量的证据 dict：

| 故障 | 修复实现 | 入口 |
| --- | --- | --- |
| 估算行高、折行后高度不一、滚不到底 | `LineHeightCache` 按文本+排版参数缓存实测折行高度；`MeasuredLayout` 前缀和偏移 + 标准滚动条几何 | `lgf_line_height` |
| 异步高亮按旧行号错色 | `TextDocument.version` 单调版本；`VersionedHighlightManager` 应用前校验批次版本，过期整批丢弃并重算 | `lgf_highlight_version` |
| 时间戳合并把远隔输入并成一步 | `InputEvent` 事件序号/显式分组决定撤销边界；`EventBoundaryUndoStack` 合并只认 `coalesce_key`，不看时间戳 | `lgf_undo_boundary` |
| 随机分片导致顺序跳位、切标签串结果 | `deterministic_partition` + 全局 `(line,col)` 归并（顺序与分片数/完成顺序无关）；`SearchSessionRouter` 按会话令牌路由、旧令牌拒绝 | `lgf_search_route` |
| 同路径覆盖后缩略图旧图 | `ContentHashThumbnailCache` 以内容 SHA-256 为键，覆盖即新哈希、必重绘 | `lgf_thumb_hash` |
| 重排后跳顶、光标丢失 | `ScrollAnchorKeeper` 捕获可视行稳定 id + 行内偏移，重排/插入/删除后按同一行恢复 | `lgf_scroll_anchor` |

其余入口 `load/build/render/validate/metrics/audit/fallback/determinism/replay`
把上述子系统装配成完整流水线（`LargeFileEditor` 门面）。

验证命令：

```bash
python -m pytest -q                 # 自带 15 个契约用例 + tests/test_largefile_behavior.py 56 个行为用例
python smoke_largefile.py           # 15 入口 + 60 项修复不变量逐条 PASS/FAIL
python smoke_largefile.py --scale   # 额外验证 40 万行布局/搜索规模（约 4 秒）
python web/largefile.py             # 模块内建自检
```

实测（WSL2 / Python 3.14）：全套 71 个测试通过；40 万行样本首次实测布局约
1 秒、二次布局全缓存命中，实测总高 12,448,580px vs 估算 8,000,000px；
40 万行 `ERROR` 搜索 135,836 命中、约 0.2s，且不同分片数签名一致。

