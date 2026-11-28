import pytest
import graphics.framegen as mod

CASES = [
    ("fgn_ui_layer_separation", (1,)),
    ("fgn_bidirectional_occlusion", (1,)),
    ("fgn_timestamp_reorder", (1,)),
    ("fgn_resolution_generation", (1,)),
    ("fgn_flow_history_reset", (1,)),
    ("fgn_interp_cadence_adaptive", (1,)),
    ("fgn_optical_flow_graph", (1,)),
    ("load_framegen", (1,)),
    ("generate_framegen", (1,)),
    ("present_framegen", (1,)),
    ("validate_framegen", (1,)),
    ("metrics_framegen", (1,)),
    ("audit_framegen", (1,)),
    ("fallback_framegen", (1,)),
    ("determinism_framegen", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
