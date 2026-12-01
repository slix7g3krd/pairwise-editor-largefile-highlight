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
