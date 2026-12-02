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

初始状态：15 个用例全部失败。当前状态：15 个用例全部通过。

## 实现说明（`web/modalstack.py`）

`ModalStackManager` 是弹层的唯一权威，六个修复点各自对应明确机制：

| 修复点 | 机制 | 入口 |
| --- | --- | --- |
| 弹层按栈管理 | `stack` 只从顶部弹入弹出，面板与遮罩成对 `mount/unmount`，关中间层只摘自己的遮罩 | `open_layer` / `close_layer` / `mst_layer_stack` |
| 滚动锁按计数 | `Host.scroll_lock_count` 开层 +1、关层 -1，归零才解锁并还原锁定时的滚动位置，不跳顶 | `Host.acquire_scroll_lock` / `release_scroll_lock` / `mst_scroll_count` |
| 键盘按栈顶分发 | 按键只投递给 `stack[-1]`，管理器侧拦截不向下冒泡，一次 Esc 只关一层 | `dispatch_key` / `mst_key_top` |
| 焦点按入场接管 | 层进入 `ENTERED` 时焦点压栈并移入层内可聚焦元素，关栈顶时逐级还焦点 | `Host.push_focus` / `pop_focus` / `mst_focus_takeover` |
| 关闭按来源去重 | 来源闸（同源只受理一次）+ 状态机闸（非 `ENTERED` 拒绝关闭）双保险 | `request_close` / `handle_back` / `mst_close_dedupe` |
| 动画按状态机 | `IDLE -> OPENING -> ENTERED -> CLOSING -> IDLE`，非法迁移拒绝并计数，重入不卡死 | `AnimState` / `_trigger` / `mst_anim_fsm` |

生命周期函数：`load_modalstack`（规整配置）、`build_modalstack`（构建栈）、
`render_modalstack`（渲染快照与遮罩 HTML）、`validate_modalstack`（不变量校验）、
`metrics_modalstack`（指标）、`audit_modalstack`（审计轨迹）、
`fallback_modalstack`（坏输入降级）、`determinism_modalstack`（确定性）、
`replay_modalstack`（事件溯源回放）。

`verify_behavior.py` 是六个故障场景的端到端行为核验脚本：

```bash
python verify_behavior.py
```
