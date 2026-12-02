# pairwise-modal-stack-scrolllock

## 领域

应用开发

## 主题

模态层栈与滚动锁定

## 说明

弹层按栈管理、滚动锁按计数、键盘按栈顶分发。

## 目录

- `web/__init__.py`
- `web/modalstack.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_modalstack.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
