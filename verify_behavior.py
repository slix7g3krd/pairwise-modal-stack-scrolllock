"""六个修复点的端到端行为验证（非评测套件，手工核对语义用）。"""

from web.modalstack import (
    ModalStackManager,
    Host,
    mst_layer_stack,
    mst_scroll_count,
    mst_key_top,
    mst_focus_takeover,
    mst_close_dedupe,
    mst_anim_fsm,
    validate_modalstack,
    determinism_modalstack,
    replay_modalstack,
    fallback_modalstack,
)


def show(title, result, *keys):
    print(f"== {title}")
    for key in keys:
        print(f"   {key}: {result[key]}")


# 1. 栈管理：关中间层，只摘自己的遮罩
r1 = mst_layer_stack(3)
show("1 弹层按栈管理", r1, "remaining_stack", "remaining_overlays",
     "overlay_removed", "other_overlays_intact")
assert r1["overlay_removed"] and r1["other_overlays_intact"]

# 2. 滚动锁计数
r2 = mst_scroll_count(3)
show("2 滚动锁按计数", r2, "locked_position", "after_one_close",
     "after_all_closed", "stays_locked_while_open",
     "restores_position_without_jump")
assert r2["stays_locked_while_open"] and r2["restores_position_without_jump"]

# 3. 键盘栈顶分发
r3 = mst_key_top(3)
show("3 键盘按栈顶分发", r3, "first_esc_target", "depth_after_first_esc",
     "only_one_layer_closed", "second_esc_target")
assert r3["only_one_layer_closed"]

# 4. 焦点接管
r4 = mst_focus_takeover(2)
show("4 焦点按入场接管", r4, "background_focus", "focus_after_second_open",
     "typing_goes_into_layer", "focus_returns_to_layer_below",
     "focus_returns_to_background")
assert r4["typing_goes_into_layer"] and r4["focus_returns_to_background"]

# 5. 关闭去重
r5 = mst_close_dedupe(1)
show("5 关闭按来源去重", r5, "hardware_back", "same_source_second_time",
     "route_pop_while_closing", "request_after_destroy", "exactly_one_close",
     "deduped_count", "fsm_rejected_count")
assert r5["exactly_one_close"]

# 6. 动画 FSM
r6 = mst_anim_fsm(1)
show("6 动画按状态机", r6, "trace", "rejected_events",
     "reentry_rejected", "never_stuck")
assert r6["reentry_rejected"] and r6["never_stuck"]

# 生命周期函数
v = validate_modalstack(3)
print("== validate:", v["valid"], v["checks"])
assert v["valid"]

d = determinism_modalstack(3)
print("== determinism:", d["deterministic"])
assert d["deterministic"]

rp = replay_modalstack(3)
print("== replay:", rp["terminal_state_matches"], rp["metrics_match"])
assert rp["terminal_state_matches"] and rp["metrics_match"]

fb = fallback_modalstack("garbage-input")
print("== fallback:", fb["repair_notes"], "usable =", fb["usable"])
assert fb["usable"]

# 额外：空栈按键被吞、坏输入不炸
empty = ModalStackManager()
assert empty.dispatch_key("Escape")["delivered"] is False
assert fallback_modalstack(-2)["usable"]
assert fallback_modalstack(None)["usable"]

# 额外：完整三层场景下 validate 始终成立（开关混合操作后不变量不破）
m = ModalStackManager()
m.open_layer({"type": "selector"})
m.open_layer({"type": "confirm"})
m.open_layer({"type": "preview"})
assert validate_modalstack(m)["valid"]
m.close_layer(m.stack[0].id, source="programmatic")  # 关最底层也保持一致
assert validate_modalstack(m)["valid"]
print("== invariants after mixed open/close: OK")

print("\nALL BEHAVIOR CHECKS PASSED")
