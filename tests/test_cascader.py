import pytest
import fullstack.cascader as mod

CASES = [
    ("csc_generation_check", (1,)),
    ("csc_backfill_by_value", (1,)),
    ("csc_clear_subtree", (1,)),
    ("csc_confirm_after_load", (1,)),
    ("csc_loading_merge", (1,)),
    ("csc_error_field", (1,)),
    ("load_cascader", (1,)),
    ("build_cascader", (1,)),
    ("render_cascader", (1,)),
    ("validate_cascader", (1,)),
    ("metrics_cascader", (1,)),
    ("audit_cascader", (1,)),
    ("fallback_cascader", (1,)),
    ("determinism_cascader", (1,)),
    ("replay_cascader", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
