"""模态层栈管理器。

对应页面三类弹层（选择器 / 确认框 / 预览）嵌套打开时的六个修复点：

1. 弹层按栈管理：``stack`` 只从顶部弹入弹出，遮罩与面板成对登记、成对拆除，
   关闭中间一层只会摘掉它自己的遮罩，下面两层的遮罩与可点状态不受影响。
2. 滚动锁按计数：每次开层 +1、每次关层 -1，只有计数归零才真正恢复页面滚动，
   并在恢复时还原打开时记录的滚动位置，不会提前恢复、不会跳顶。
3. 键盘按栈顶分发：Esc / Tab 等按键只投递给栈顶层，事件在管理器侧拦截，
   不再向下面层冒泡，按一次 Esc 只会关闭最上一层。
4. 焦点按入场接管：层进入 ``ENTERED`` 时把焦点移入层内首个可聚焦元素，
   退出时把焦点还给上层（或开层前的原始焦点），背景输入框不会被盲打写入。
5. 关闭按来源去重：同一次关闭请求可能由遮罩点击、Esc、系统返回键、路由返回
   多路同时触发；状态机保证离开态层拒绝再次关闭，来源记录保证同源不重复受理。
6. 动画按状态机：``IDLE -> OPENING -> ENTERED -> CLOSING -> IDLE``，
   非法迁移被拒绝并计数，动画重入（对已在 CLOSING 的层再次请求关闭）不会卡住。

模块不依赖真实 DOM，``Host`` 是对宿主环境（滚动容器 / 焦点 / 遮罩）的抽象，
方便在纯 Python 下回放与断言。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from enum import Enum
from itertools import count as _count
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


__all__ = [
    "AnimState",
    "Layer",
    "ModalStackManager",
    "mst_layer_stack",
    "mst_scroll_count",
    "mst_key_top",
    "mst_focus_takeover",
    "mst_close_dedupe",
    "mst_anim_fsm",
    "load_modalstack",
    "build_modalstack",
    "render_modalstack",
    "validate_modalstack",
    "metrics_modalstack",
    "audit_modalstack",
    "fallback_modalstack",
    "determinism_modalstack",
    "replay_modalstack",
]


# ---------------------------------------------------------------------------
# 6) 动画状态机
# ---------------------------------------------------------------------------

class AnimState(str, Enum):
    """弹层动画状态机的五个状态。"""

    IDLE = "IDLE"
    OPENING = "OPENING"
    ENTERED = "ENTERED"
    CLOSING = "CLOSING"


# 合法迁移表；表外的事件一律拒绝，动画重入不会把状态机打穿。
_FSM_TRANSITIONS: Dict[AnimState, Dict[str, AnimState]] = {
    AnimState.IDLE: {"enter_start": AnimState.OPENING},
    AnimState.OPENING: {"enter_end": AnimState.ENTERED},
    AnimState.ENTERED: {"exit_start": AnimState.CLOSING},
    AnimState.CLOSING: {"exit_end": AnimState.IDLE},
}


# ---------------------------------------------------------------------------
# 宿主环境抽象（真实项目里替换成 DOM 实现即可）
# ---------------------------------------------------------------------------

class Host:
    """对页面宿主能力的抽象：滚动锁、滚动位置、焦点、遮罩。

    - ``scroll_locked`` 只有在锁计数 > 0 时为真；
    - 加锁时记下当前滚动位置，解锁归零时长复原样，不跳顶部；
    - 焦点由管理器显式指派，宿主只负责记录当前焦点。
    """

    def __init__(self) -> None:
        self.scroll_lock_count = 0
        self.scroll_y = 0
        self.locked_scroll_y: Optional[int] = None
        self.focused: Optional[str] = "background-search-input"
        self.overlays: List[str] = []
        # 焦点历史：每次开层把当前焦点压栈，关层时逐级还焦点。
        self.focus_history: List[Optional[str]] = []

    # -- 滚动锁（计数式）--------------------------------------------------

    def acquire_scroll_lock(self) -> None:
        if self.scroll_lock_count == 0:
            self.locked_scroll_y = self.scroll_y
        self.scroll_lock_count += 1

    def release_scroll_lock(self) -> int:
        if self.scroll_lock_count > 0:
            self.scroll_lock_count -= 1
        if self.scroll_lock_count == 0:
            if self.locked_scroll_y is not None:
                self.scroll_y = self.locked_scroll_y
                self.locked_scroll_y = None
        return self.scroll_lock_count

    @property
    def scroll_locked(self) -> bool:
        return self.scroll_lock_count > 0

    # -- 焦点 -------------------------------------------------------------

    def push_focus(self, target: Optional[str]) -> None:
        self.focus_history.append(self.focused)
        self.focused = target

    def pop_focus(self) -> Optional[str]:
        previous = self.focus_history.pop() if self.focus_history else None
        self.focused = previous
        return previous

    # -- 遮罩 -------------------------------------------------------------

    def mount_overlay(self, layer_id: str) -> None:
        if layer_id not in self.overlays:
            self.overlays.append(layer_id)

    def unmount_overlay(self, layer_id: str) -> None:
        if layer_id in self.overlays:
            self.overlays.remove(layer_id)


# ---------------------------------------------------------------------------
# 弹层描述与层实例
# ---------------------------------------------------------------------------

# layer_type -> 默认首个可聚焦元素（对应题目里“弹层内有输入框”）。
_DEFAULT_AUTOFOCUS: Dict[str, str] = {
    "selector": "selector-search-input",
    "confirm": "confirm-confirm-button",
    "preview": "preview-close-button",
}

# 默认演示场景：连续打开的三层。
DEFAULT_LAYER_TYPES: Tuple[str, ...] = ("selector", "confirm", "preview")
_ID_COUNTER = _count(1)


def _next_id() -> str:
    return f"layer-{next(_ID_COUNTER)}"


@dataclass
class Layer:
    """一个弹层实例：面板与自己的遮罩成对存在。"""

    id: str
    type: str
    z_index: int
    autofocus: Optional[str]
    state: AnimState = AnimState.IDLE
    # 该层受理过的关闭来源；同源再次请求直接去重。
    close_sources: List[str] = field(default_factory=list)
    opened_at_event: int = 0

    def snapshot(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "zIndex": self.z_index,
            "state": self.state.value,
            "autofocus": self.autofocus,
            "closeSources": list(self.close_sources),
        }


# ---------------------------------------------------------------------------
# 核心管理器：栈 + 计数锁 + 栈顶键盘 + 焦点接管 + 关闭去重 + 动画 FSM
# ---------------------------------------------------------------------------

class ModalStackManager:
    """模态层栈的唯一权威，所有开/关/键盘/焦点/动画行为都经它协调。"""

    def __init__(self, host: Optional[Host] = None) -> None:
        self.host = host or Host()
        self.stack: List[Layer] = []
        self.event_log: List[Dict[str, Any]] = []
        self.fsm_log: List[Dict[str, Any]] = []
        self._event_seq = 0
        self.metrics: Dict[str, int] = {
            "open_requested": 0,
            "open_completed": 0,
            "close_requested": 0,
            "close_completed": 0,
            "close_deduped_by_source": 0,
            "close_rejected_by_fsm": 0,
            "key_dispatched": 0,
            "key_swallowed_off_top": 0,
            "fsm_rejected": 0,
            "scroll_lock_acquired": 0,
            "scroll_lock_released": 0,
            "focus_taken": 0,
            "focus_restored": 0,
            "max_depth": 0,
        }

    # -- 内部工具 ----------------------------------------------------------

    def _log(self, kind: str, **payload: Any) -> None:
        self._event_seq += 1
        entry = {"seq": self._event_seq, "kind": kind}
        entry.update(payload)
        self.event_log.append(entry)

    def _resolve(self, layer_id: Optional[str]) -> Optional[Layer]:
        if layer_id is None:
            return self.stack[-1] if self.stack else None
        for layer in self.stack:
            if layer.id == layer_id:
                return layer
        return None

    def _trigger(self, layer: Layer, event: str) -> bool:
        """驱动单层动画状态机；非法迁移拒绝并计数（动画重入安全）。"""
        allowed = _FSM_TRANSITIONS.get(layer.state, {})
        if event not in allowed:
            self.metrics["fsm_rejected"] += 1
            self.fsm_log.append(
                {
                    "layer": layer.id,
                    "from": layer.state.value,
                    "event": event,
                    "accepted": False,
                }
            )
            return False
        before = layer.state
        layer.state = allowed[event]
        self.fsm_log.append(
            {
                "layer": layer.id,
                "from": before.value,
                "event": event,
                "to": layer.state.value,
                "accepted": True,
            }
        )
        return True

    # -- 1) 栈管理 + 2) 计数滚动锁 + 4) 入场焦点接管 + 6) 动画 FSM：开层 ----

    def open_layer(self, spec: Optional[Dict[str, Any]] = None) -> Layer:
        """打开一层：登记入栈、挂自己的遮罩、加一次滚动锁、入场后接管焦点。"""
        spec = spec or {}
        self.metrics["open_requested"] += 1

        layer_type = str(spec.get("type", "selector"))
        layer_id = spec.get("id") or _next_id()
        if self._resolve(layer_id) is not None:
            raise ValueError(f"layer id already in stack: {layer_id}")
        autofocus = spec.get("autofocus", _DEFAULT_AUTOFOCUS.get(layer_type))
        z_index = 1000 + len(self.stack) * 10

        layer = Layer(
            id=str(layer_id),
            type=layer_type,
            z_index=z_index,
            autofocus=autofocus,
        )
        layer.opened_at_event = self._event_seq + 1

        # 入场动画：IDLE -> OPENING
        self._trigger(layer, "enter_start")
        self.stack.append(layer)
        self.host.mount_overlay(layer.id)

        # 每开一层加一次滚动锁（计数式，首次才记录滚动位置）。
        self.host.acquire_scroll_lock()
        self.metrics["scroll_lock_acquired"] += 1

        # OPENING -> ENTERED；入场完成瞬间接管焦点。
        self._trigger(layer, "enter_end")
        self.host.push_focus(layer.autofocus)
        self.metrics["focus_taken"] += 1

        self.metrics["open_completed"] += 1
        self.metrics["max_depth"] = max(self.metrics["max_depth"], len(self.stack))
        self._log(
            "open",
            layer=layer.id,
            depth=len(self.stack),
            scroll_lock=self.host.scroll_lock_count,
            focus=self.host.focused,
        )
        return layer

    # -- 5) 关闭去重 + 6) FSM：请求关闭（不立刻拆 DOM）---------------------

    def request_close(
        self, layer_id: Optional[str] = None, source: str = "unknown"
    ) -> Dict[str, Any]:
        """请求关闭某层（默认栈顶）。

        返回 ``accepted`` 表示本次请求被受理。去重有两道闸：

        - 来源闸：同一来源对同一层只受理一次（系统返回键与路由返回同时来，
          即便 source 相同也只会过一个）；
        - 状态机闸：只有 ``ENTERED`` 能收到 ``exit_start``，已经在
          ``CLOSING``/``IDLE`` 的层再次收到关闭请求会被 FSM 拒绝，
          因此一次操作触发两路关闭也不会重入动画。
        """
        self.metrics["close_requested"] += 1
        layer = self._resolve(layer_id)
        result: Dict[str, Any] = {
            "accepted": False,
            "reason": "",
            "layer": layer.id if layer else None,
            "source": source,
        }

        if layer is None:
            result["reason"] = "no_such_layer"
            self.metrics["close_rejected_by_fsm"] += 1
            self._log("close_rejected", **result)
            return result

        if source in layer.close_sources:
            self.metrics["close_deduped_by_source"] += 1
            result["reason"] = "duplicate_source"
            self._log("close_deduped", **result)
            return result

        if not self._trigger(layer, "exit_start"):
            # FSM 拒绝：层不在 ENTERED（正在关闭或已销毁），动画不会重入。
            self.metrics["close_rejected_by_fsm"] += 1
            result["reason"] = f"fsm_no_transition_from_{layer.state.value}"
            self._log("close_rejected", **result)
            return result

        layer.close_sources.append(source)
        result["accepted"] = True
        result["reason"] = "accepted"
        self._log("close_request", **result)
        return result

    def exit_end(self, layer_id: Optional[str] = None) -> bool:
        """关闭动画结束：CLOSING -> IDLE，并执行栈/遮罩/锁/焦点的成对拆除。"""
        layer = self._resolve(layer_id)
        if layer is None:
            return False
        if not self._trigger(layer, "exit_end"):
            return False
        self._finalize_close(layer)
        return True

    def close_layer(
        self, layer_id: Optional[str] = None, source: str = "unknown"
    ) -> Dict[str, Any]:
        """便捷方法：请求关闭并同步播完退场动画（测试/回放用）。"""
        decision = self.request_close(layer_id, source=source)
        if decision["accepted"]:
            self.exit_end(decision["layer"])
        return decision

    def _finalize_close(self, layer: Layer) -> None:
        """成对拆除：只摘本层遮罩、只释放本层加的锁、焦点按栈顶归还。"""
        was_top = bool(self.stack) and self.stack[-1] is layer
        if layer in self.stack:
            self.stack.remove(layer)
        self.host.unmount_overlay(layer.id)

        remaining = self.host.release_scroll_lock()
        self.metrics["scroll_lock_released"] += 1

        # 焦点始终属于栈顶层：只有关闭的是栈顶时才把焦点还给新栈顶
        # （栈空则回到开层前的原始焦点）；关闭中间/底层不扰动当前焦点，
        # 但要把该层登记在焦点历史里的记录清掉，避免历史与栈错位。
        if was_top:
            self.host.pop_focus()
        else:
            if layer.autofocus in self.host.focus_history:
                self.host.focus_history.remove(layer.autofocus)
        self.metrics["focus_restored"] += 1

        self.metrics["close_completed"] += 1
        self._log(
            "close_end",
            layer=layer.id,
            depth=len(self.stack),
            scroll_lock=remaining,
            focus=self.host.focused,
            overlays=list(self.host.overlays),
        )

    # -- 3) 键盘按栈顶分发 -------------------------------------------------

    def dispatch_key(self, key: str, source: str = "keyboard") -> Dict[str, Any]:
        """把按键只投递给栈顶层；栈为空时吞掉，绝不向下面的层冒泡。"""
        if not self.stack:
            self.metrics["key_swallowed_off_top"] += 1
            self._log("key_swallowed", key=key)
            return {"delivered": False, "reason": "empty_stack", "layer": None}

        top = self.stack[-1]
        self.metrics["key_dispatched"] += 1
        effect: Dict[str, Any] = {"delivered": True, "layer": top.id, "key": key}

        if key == "Escape":
            # 一次 Esc 只作用于栈顶；request_close 的去重保证不连关两层。
            decision = self.request_close(top.id, source=f"esc:{source}")
            effect["close"] = decision
        else:
            # 其它按键（Tab/输入字符）由栈顶层内部处理，事件不外溢。
            effect["handled_by"] = top.id
        self._log("key_dispatch", key=key, layer=top.id)
        return effect

    # -- 系统返回键 / 路由返回：同一次操作的两路触发 ------------------------

    def handle_back(self, source: str = "hardware-back") -> Dict[str, Any]:
        """系统返回键或路由返回都走同一个关闭入口，由去重逻辑收敛成一次。"""
        return self.close_layer(source=source)

    # -- 状态快照 ----------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        return {
            "depth": len(self.stack),
            "stack": [layer.snapshot() for layer in self.stack],
            "overlays": list(self.host.overlays),
            "scroll_lock_count": self.host.scroll_lock_count,
            "scroll_locked": self.host.scroll_locked,
            "scroll_y": self.host.scroll_y,
            "focused": self.host.focused,
            "focus_history": list(self.host.focus_history),
            "top": self.stack[-1].id if self.stack else None,
            "metrics": dict(self.metrics),
        }


# ---------------------------------------------------------------------------
# 输入规整：把各种外部输入统一成 (descriptor, host)
# ---------------------------------------------------------------------------

def _as_int(value: Any, default: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(n, 0)


def _normalize_layer_spec(raw: Any, index: int) -> Dict[str, Any]:
    if isinstance(raw, str):
        raw = {"type": raw}
    if not isinstance(raw, dict):
        raw = {}
    layer_type = str(raw.get("type", DEFAULT_LAYER_TYPES[index % len(DEFAULT_LAYER_TYPES)]))
    return {
        "id": raw.get("id") or f"layer-{index + 1}",
        "type": layer_type,
        "autofocus": raw.get("autofocus", _DEFAULT_AUTOFOCUS.get(layer_type)),
    }


def _coerce_descriptor(value: Any) -> Dict[str, Any]:
    """把 int / list / dict / None 统一成描述符结构。"""
    if isinstance(value, ModalStackManager):
        return {
            "layers": [
                {"id": layer.id, "type": layer.type, "autofocus": layer.autofocus}
                for layer in value.stack
            ],
            "host": value.host,
        }
    if value is None:
        value = 1
    if isinstance(value, int):
        n = max(value, 0)
        return {
            "layers": [
                _normalize_layer_spec(DEFAULT_LAYER_TYPES[i % 3], i)
                for i in range(n)
            ]
        }
    if isinstance(value, (list, tuple)):
        return {"layers": [_normalize_layer_spec(item, i) for i, item in enumerate(value)]}
    if isinstance(value, dict):
        layers = value.get("layers")
        if isinstance(layers, (list, tuple)):
            descriptor = {
                "layers": [
                    _normalize_layer_spec(item, i) for i, item in enumerate(layers)
                ]
            }
        else:
            descriptor = {
                "layers": [
                    _normalize_layer_spec(
                        {"type": value.get("type", "selector"), **value}, 0
                    )
                ]
            }
        if "host" in value:
            descriptor["host"] = value["host"]
        return descriptor
    # 无法识别的输入：退化成单层默认描述。
    return {"layers": [_normalize_layer_spec("selector", 0)]}


def _build_manager(descriptor: Dict[str, Any]) -> ModalStackManager:
    host = descriptor.get("host")
    manager = ModalStackManager(host=host if isinstance(host, Host) else None)
    for spec in descriptor.get("layers", []):
        manager.open_layer(spec)
    return manager


def _coerce_manager(value: Any) -> ModalStackManager:
    """入参可能是现成管理器、描述符或层数 int，统一拿到一个管理器。"""
    if isinstance(value, ModalStackManager):
        return value
    return _build_manager(_coerce_descriptor(value))


# ---------------------------------------------------------------------------
# 六个核心修复点的可执行演示 / 验证函数（mst_*）
# ---------------------------------------------------------------------------

def mst_layer_stack(n: Any = 1) -> Dict[str, Any]:
    """修复点 1：弹层按栈管理 —— 开三层、关中间层，只摘它自己的遮罩。"""
    n = max(_as_int(n, 1), 3)
    manager = _coerce_manager(n)
    before = manager.snapshot()

    middle = manager.stack[1]
    manager.close_layer(middle.id, source="mask-click")
    after = manager.snapshot()

    return {
        "point": "layer-stack",
        "opened": before["depth"],
        "closed_layer": middle.id,
        "remaining_stack": [layer["id"] for layer in after["stack"]],
        "remaining_overlays": after["overlays"],
        "overlay_removed": middle.id not in after["overlays"],
        "other_overlays_intact": set(after["overlays"])
        == {layer.id for layer in manager.stack},
        "top_after_close": after["top"],
        "snapshot": after,
    }


def mst_scroll_count(n: Any = 1) -> Dict[str, Any]:
    """修复点 2：滚动锁按计数 —— 关中间层不解锁页面，全部关闭才还原位置。"""
    n = max(_as_int(n, 1), 3)
    # 先把页面滚到 420px，再开层：首次加锁记录的就是用户真实滚动位置。
    manager = ModalStackManager()
    manager.host.scroll_y = 420
    specs = [_normalize_layer_spec(DEFAULT_LAYER_TYPES[i % 3], i) for i in range(n)]
    for spec in specs:
        manager.open_layer(spec)
    host = manager.host
    locked_position = host.locked_scroll_y

    manager.close_layer(manager.stack[1].id, source="mask-click")
    middle_state = {
        "count": host.scroll_lock_count,
        "locked": host.scroll_locked,
        "position": host.scroll_y,
    }

    while manager.stack:
        manager.close_layer(manager.stack[-1].id, source="esc")
    final_state = {
        "count": host.scroll_lock_count,
        "locked": host.scroll_locked,
        "position": host.scroll_y,
    }

    return {
        "point": "scroll-count",
        "locked_position": locked_position,
        "after_one_close": middle_state,
        "after_all_closed": final_state,
        "stays_locked_while_open": middle_state["locked"] is True,
        "restores_position_without_jump": final_state["position"] == locked_position,
        "fully_unlocked_at_zero": final_state["count"] == 0,
    }


def mst_key_top(n: Any = 1) -> Dict[str, Any]:
    """修复点 3：键盘按栈顶分发 —— Esc 只关栈顶，一次按键不连关两层。"""
    n = max(_as_int(n, 1), 3)
    manager = _coerce_manager(n)
    top_before = manager.stack[-1].id
    depth_before = len(manager.stack)

    effect = manager.dispatch_key("Escape")
    # 退场动画在同一事件循环内播完（真实 DOM 中由 transitionend 触发）。
    if effect.get("close", {}).get("accepted"):
        manager.exit_end(effect["layer"])
    after_first = manager.snapshot()

    # 再按一次 Esc，只作用于新的栈顶，旧栈顶不会被二次关闭。
    second = manager.dispatch_key("Escape")
    if second.get("close", {}).get("accepted"):
        manager.exit_end(second["layer"])
    after_second = manager.snapshot()

    return {
        "point": "key-top",
        "depth_before": depth_before,
        "first_esc_target": top_before,
        "first_esc_effect": effect,
        "depth_after_first_esc": after_first["depth"],
        "only_one_layer_closed": after_first["depth"] == depth_before - 1,
        "second_esc_target": second.get("layer"),
        "depth_after_second_esc": after_second["depth"],
        "no_cross_layer_bubbling": top_before
        not in [layer["id"] for layer in after_first["stack"]],
    }


def mst_focus_takeover(n: Any = 1) -> Dict[str, Any]:
    """修复点 4：焦点按入场接管 —— 打字进弹层输入框，关层逐级还焦点。"""
    n = max(_as_int(n, 1), 2)
    manager = ModalStackManager()
    background = manager.host.focused

    first = manager.open_layer({"type": "selector"})
    focus_after_first = manager.host.focused
    second = manager.open_layer({"type": "confirm"})
    focus_after_second = manager.host.focused

    manager.close_layer(second.id, source="esc")
    focus_after_close_top = manager.host.focused
    manager.close_layer(first.id, source="esc")
    focus_after_close_all = manager.host.focused

    return {
        "point": "focus-takeover",
        "background_focus": background,
        "focus_after_first_open": focus_after_first,
        "focus_after_second_open": focus_after_second,
        "typing_goes_into_layer": focus_after_second == second.autofocus,
        "focus_after_top_close": focus_after_close_top,
        "focus_returns_to_layer_below": focus_after_close_top == first.autofocus,
        "focus_after_all_closed": focus_after_close_all,
        "focus_returns_to_background": focus_after_close_all == background,
    }


def mst_close_dedupe(n: Any = 1) -> Dict[str, Any]:
    """修复点 5：关闭按来源去重 —— 系统返回键与路由返回同触发，只关一次。"""
    manager = _coerce_manager(max(_as_int(n, 1), 1))
    target = manager.stack[-1]
    depth_before = len(manager.stack)

    hardware = manager.request_close(target.id, source="hardware-back")
    # 同层在 CLOSING 期间，路由返回也来关一次：先撞来源/状态机闸。
    route_same_source = manager.request_close(target.id, source="hardware-back")
    route = manager.request_close(target.id, source="route-pop")
    exited = manager.exit_end(target.id)
    # 动画结束后再来一路：FSM 已在 IDLE 且层已出栈，拒绝。
    after_destroy = manager.request_close(target.id, source="route-pop")

    return {
        "point": "close-dedupe",
        "depth_before": depth_before,
        "hardware_back": hardware,
        "same_source_second_time": route_same_source,
        "route_pop_while_closing": route,
        "exit_end_applied": exited,
        "request_after_destroy": after_destroy,
        "exactly_one_close": manager.metrics["close_completed"] == 1,
        "deduped_count": manager.metrics["close_deduped_by_source"],
        "fsm_rejected_count": manager.metrics["close_rejected_by_fsm"],
        "depth_after": len(manager.stack),
    }


def mst_anim_fsm(n: Any = 1) -> Dict[str, Any]:
    """修复点 6：动画按状态机 —— 合法迁移全通过，重入/跳变被拒绝不卡死。"""
    manager = ModalStackManager()
    layer = Layer(id="fsm-probe", type="confirm", z_index=1000,
                  autofocus="confirm-confirm-button")

    trace: List[Dict[str, Any]] = []

    def step(event: str) -> None:
        accepted = manager._trigger(layer, event)
        trace.append({"event": event, "state": layer.state.value, "accepted": accepted})

    step("enter_start")  # IDLE -> OPENING
    step("enter_end")    # OPENING -> ENTERED
    step("enter_end")    # ENTERED 上重复入场事件：拒绝
    step("exit_start")   # ENTERED -> CLOSING
    step("exit_start")   # CLOSING 上重入退场：拒绝（动画重入安全）
    step("exit_end")     # CLOSING -> IDLE
    step("exit_end")     # IDLE 上无迁移：拒绝

    return {
        "point": "anim-fsm",
        "trace": trace,
        "final_state": layer.state.value,
        "rejected_events": manager.metrics["fsm_rejected"],
        "legal_path": [t["state"] for t in trace[:2]] == ["OPENING", "ENTERED"],
        "reentry_rejected": trace[4]["accepted"] is False,
        "never_stuck": layer.state == AnimState.IDLE,
    }


# ---------------------------------------------------------------------------
# 生命周期函数：load / build / render / validate / metrics / audit
# fallback / determinism / replay
# ---------------------------------------------------------------------------

def load_modalstack(spec: Any = 1) -> Dict[str, Any]:
    """加载并规整外部配置，不产生实例；标注异常与是否触发降级。"""
    issues: List[str] = []
    if spec is None:
        issues.append("spec_is_none:use_default")
        spec = 1
    if isinstance(spec, int) and spec < 0:
        issues.append("negative_layer_count:clamp_to_zero")
    if not isinstance(spec, (int, dict, list, tuple, ModalStackManager)):
        issues.append(f"unrecognized_type_{type(spec).__name__}:fallback_single_layer")

    descriptor = _coerce_descriptor(spec)
    ids = [layer["id"] for layer in descriptor["layers"]]
    if len(ids) != len(set(ids)):
        issues.append("duplicate_layer_ids")

    return {
        "descriptor": descriptor,
        "layer_count": len(descriptor["layers"]),
        "issues": issues,
        "fallback_used": bool(issues),
    }


def build_modalstack(spec: Any = 1) -> ModalStackManager:
    """按描述符构建一个已开好层的栈管理器。"""
    loaded = load_modalstack(spec)
    return _build_manager(loaded["descriptor"])


def render_modalstack(spec: Any = 1) -> Dict[str, Any]:
    """渲染快照：每层的遮罩/面板/zIndex/状态/焦点与页面锁状态。"""
    manager = _coerce_manager(spec)
    snap = manager.snapshot()
    overlays = [
        {
            "layerId": layer["id"],
            "zIndex": layer["zIndex"],
            "state": layer["state"],
            "mask": f'<div class="modal-mask" data-layer="{layer["id"]}" '
                    f'style="z-index:{layer["zIndex"]}"></div>',
            "panel": f'<div class="modal-panel" role="dialog" aria-modal="true" '
                     f'data-layer="{layer["id"]}" style="z-index:{layer["zIndex"] + 1}">'
                     f"</div>",
        }
        for layer in snap["stack"]
    ]
    return {
        "depth": snap["depth"],
        "top": snap["top"],
        "overlays": overlays,
        "page_scroll_locked": snap["scroll_locked"],
        "focused": snap["focused"],
        "html": "".join(item["mask"] + item["panel"] for item in overlays),
        "snapshot": snap,
    }


def validate_modalstack(spec: Any = 1) -> Dict[str, Any]:
    """校验栈的不变量：遮罩与层成对、锁计数等于深度、焦点在栈顶层内。"""
    manager = _coerce_manager(spec)
    snap = manager.snapshot()
    layer_ids = {layer["id"] for layer in snap["stack"]}

    checks = {
        "overlay_matches_stack": set(snap["overlays"]) == layer_ids,
        "scroll_lock_equals_depth": snap["scroll_lock_count"] == snap["depth"],
        "focus_inside_top_layer": (
            snap["focused"] is None
            or snap["top"] is None
            or snap["focused"]
            == next(
                (layer["autofocus"] for layer in snap["stack"]
                 if layer["id"] == snap["top"]),
                None,
            )
        ),
        "z_index_monotonic": [
            layer["zIndex"] for layer in snap["stack"]
        ] == sorted(layer["zIndex"] for layer in snap["stack"]),
        "all_entered": all(layer["state"] == AnimState.ENTERED.value
                           for layer in snap["stack"]),
    }
    return {
        "valid": all(checks.values()),
        "checks": checks,
        "depth": snap["depth"],
        "issues": [name for name, ok in checks.items() if not ok],
    }


def metrics_modalstack(spec: Any = 1) -> Dict[str, int]:
    """返回管理器的计数指标（开/关/去重/FSM 拒绝/锁/焦点/最大深度）。"""
    manager = _coerce_manager(spec)
    return dict(manager.metrics)


def audit_modalstack(spec: Any = 1) -> Dict[str, Any]:
    """深度审计：结构校验 + 指标 + 完整事件轨迹 + FSM 迁移轨迹。"""
    manager = _coerce_manager(spec)
    validation = validate_modalstack(manager)
    return {
        "valid": validation["valid"],
        "validation": validation,
        "snapshot": manager.snapshot(),
        "metrics": dict(manager.metrics),
        "event_log": list(manager.event_log),
        "fsm_log": list(manager.fsm_log),
    }


def fallback_modalstack(spec: Any = None) -> Dict[str, Any]:
    """异常输入降级：任何坏输入都能得到一个可用栈，并附修复说明。"""
    notes: List[str] = []
    if spec is None:
        notes.append("none_spec:default_single_selector_layer")
        spec = 1
    if not isinstance(spec, (int, dict, list, tuple, ModalStackManager)):
        notes.append(f"type_{type(spec).__name__}:coerced_to_single_layer")
        spec = 1
    if isinstance(spec, int) and spec < 0:
        notes.append("negative_count:clamped_to_zero")
        spec = 0

    loaded = load_modalstack(spec)
    manager = _build_manager(loaded["descriptor"])
    return {
        "manager": manager,
        "snapshot": manager.snapshot(),
        "repair_notes": notes + loaded["issues"],
        "usable": validate_modalstack(manager)["valid"],
    }


def _synthetic_events(manager: ModalStackManager, n: int) -> List[Dict[str, Any]]:
    """合成一串确定性事件：逐层打开，再从栈顶逐层 Esc 关闭。"""
    events: List[Dict[str, Any]] = []
    for i in range(n):
        spec = _normalize_layer_spec(DEFAULT_LAYER_TYPES[i % 3], i)
        manager.open_layer(spec)
        events.append({"op": "open", "type": spec["type"]})
    while manager.stack:
        top_id = manager.stack[-1].id
        manager.dispatch_key("Escape")
        manager.exit_end(top_id)
        events.append({"op": "close", "source": "esc", "layer": top_id})
    return events


def determinism_modalstack(n: Any = 1) -> Dict[str, Any]:
    """同一事件序列跑两遍，快照与指标必须逐字段一致（无随机/无隐藏状态）。"""
    n = max(_as_int(n, 1), 1)

    first = ModalStackManager()
    events_a = _synthetic_events(first, n)
    snap_a = first.snapshot()
    metrics_a = dict(first.metrics)

    second = ModalStackManager()
    events_b = _synthetic_events(second, n)
    snap_b = second.snapshot()
    metrics_b = dict(second.metrics)

    return {
        "events": events_a,
        "event_sequences_equal": events_a == events_b,
        "snapshots_equal": snap_a == snap_b,
        "metrics_equal": metrics_a == metrics_b,
        "final_depth_a": snap_a["depth"],
        "final_depth_b": snap_b["depth"],
        "deterministic": events_a == events_b
        and snap_a == snap_b
        and metrics_a == metrics_b,
    }


def replay_modalstack(spec: Any = 1) -> Dict[str, Any]:
    """事件溯源回放：把事件日志在新管理器上重放，终态必须与原管理器一致。"""
    n = max(_as_int(spec, 1), 1) if not isinstance(spec, (dict, list, tuple,
                                                           ModalStackManager)) else 1
    source = ModalStackManager()
    _synthetic_events(source, n)
    expected = source.snapshot()

    replay = ModalStackManager()
    # 依据原始事件轨迹回放（open 与 close_end 是终态相关事件）。
    open_index = 0
    for entry in source.event_log:
        if entry["kind"] == "open":
            layer_type = DEFAULT_LAYER_TYPES[open_index % 3]
            replay.open_layer(
                {"id": entry["layer"], "type": layer_type,
                 "autofocus": _DEFAULT_AUTOFOCUS[layer_type]}
            )
            open_index += 1
        elif entry["kind"] == "close_end":
            layer = replay._resolve(entry["layer"])
            if layer is not None:
                # 忠实重放：原始关闭来自 Esc 键盘分发，回放走同一条路径，
                # 去重与 FSM 语义保持一致。
                replay.dispatch_key("Escape", source="replay")
                replay.exit_end(layer.id)

    actual = replay.snapshot()
    # 序列号/日志长度允许不同，比较终态语义字段。
    keys = ("depth", "stack", "overlays", "scroll_lock_count", "scroll_locked",
            "scroll_y", "focused", "top")
    # 指标只比较与来源无关的结构项；关闭来源计数属于路径差异，不纳入回放等价性。
    metric_keys = (
        "open_requested", "open_completed", "close_completed",
        "key_dispatched", "scroll_lock_acquired", "scroll_lock_released",
        "focus_taken", "focus_restored", "max_depth",
    )
    return {
        "replayed_events": len(source.event_log),
        "terminal_state_matches": all(
            copy.deepcopy(actual[key]) == copy.deepcopy(expected[key]) for key in keys
        ),
        "expected": {key: expected[key] for key in keys},
        "actual": {key: actual[key] for key in keys},
        "metrics_match": all(
            actual["metrics"][key] == expected["metrics"][key] for key in metric_keys
        ),
    }
