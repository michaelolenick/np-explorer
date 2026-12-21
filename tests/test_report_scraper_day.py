"""2026-12-21: the daily report counted a distributed scraper as 419,658 human visitors, and said "failed validation twice" when the
narrative was really cut off at the token limit."""
from app import report


def test_narrative_says_why_it_failed():
    def ask(msgs):
        raise RuntimeError("the narrative hit the token limit and was cut off")
    text, status = report.narrative({"metrics": {}}, ask=ask)
    assert text is None and "token limit" in status and "validation" not in status


def test_single_hit_thresholds_are_the_reclass_thresholds():
    import importlib.util, pathlib
    p = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "reclass_bots.py"
    spec = importlib.util.spec_from_file_location("reclass_bots_mod", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert (mod.SINGLE_FLOOD, mod.SINGLE_SHARE) == (report.SINGLE_FLOOD, report.SINGLE_SHARE)


def test_partial_data_is_marked_in_the_data_section():
    import inspect
    assert "PARTIAL" in inspect.getsource(report.details)
