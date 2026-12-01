import pytest
import web.largefile as mod

CASES = [
    ("lgf_line_height", (1,)),
    ("lgf_highlight_version", (1,)),
    ("lgf_undo_boundary", (1,)),
    ("lgf_search_route", (1,)),
    ("lgf_thumb_hash", (1,)),
    ("lgf_scroll_anchor", (1,)),
    ("load_largefile", (1,)),
    ("build_largefile", (1,)),
    ("render_largefile", (1,)),
    ("validate_largefile", (1,)),
    ("metrics_largefile", (1,)),
    ("audit_largefile", (1,)),
    ("fallback_largefile", (1,)),
    ("determinism_largefile", (1,)),
    ("replay_largefile", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
