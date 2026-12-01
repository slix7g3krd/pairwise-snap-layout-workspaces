import pytest
import desktop.snaplayout as mod

CASES = [
    ("snp_logical_threshold", (1,)),
    ("snp_workarea_edge", (1,)),
    ("snp_drop_after_switch", (1,)),
    ("snp_size_snapshot", (1,)),
    ("snp_split_ratio", (1,)),
    ("snp_window_identity", (1,)),
    ("load_snaplayout", (1,)),
    ("build_snaplayout", (1,)),
    ("render_snaplayout", (1,)),
    ("validate_snaplayout", (1,)),
    ("metrics_snaplayout", (1,)),
    ("audit_snaplayout", (1,)),
    ("fallback_snaplayout", (1,)),
    ("determinism_snaplayout", (1,)),
    ("replay_snaplayout", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
