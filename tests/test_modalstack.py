import pytest
import web.modalstack as mod

CASES = [
    ("mst_layer_stack", (1,)),
    ("mst_scroll_count", (1,)),
    ("mst_key_top", (1,)),
    ("mst_focus_takeover", (1,)),
    ("mst_close_dedupe", (1,)),
    ("mst_anim_fsm", (1,)),
    ("load_modalstack", (1,)),
    ("build_modalstack", (1,)),
    ("render_modalstack", (1,)),
    ("validate_modalstack", (1,)),
    ("metrics_modalstack", (1,)),
    ("audit_modalstack", (1,)),
    ("fallback_modalstack", (1,)),
    ("determinism_modalstack", (1,)),
    ("replay_modalstack", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
