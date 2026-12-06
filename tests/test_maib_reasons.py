from loader import maib_reasons as m

REPORT = """
SECTION 1 - FACTUAL INFORMATION
text text
CONCLUSIONS
Safety issues directly contributing to the accident
1. The skipper had been awake for 22 hours and was suffering from fatigue.
2. No lookout was kept, and the autopilot was left engaged with no watch alarm.
3. The vessel's stability was reduced by the unsecured catch.
""" + "x" * 500 + """
SECTION 5 - RECOMMENDATIONS
Recommendations: the weather was not a factor.
"""

TOC_ONLY = """
CONTENTS
CONCLUSIONS
RECOMMENDATIONS
"""


def test_conclusions_section_found_and_bounded():
    c = m.conclusions(REPORT)
    assert c and "fatigue" in c and "weather" not in c


def test_toc_line_is_not_a_conclusions_section():
    assert m.conclusions(TOC_ONLY) is None


def test_several_reasons_per_document():
    got = {r["reason"]: r for r in m.classify(REPORT)}
    assert {"fatigue", "lookout", "autopilot", "stability-loading"} <= set(got)
    assert "weather" not in got
    assert all(r["basis"] == "conclusions" for r in got.values())
    assert "fatigue" in got["fatigue"]["evidence"]


def test_text_only_documents_need_repeated_hits():
    one = "A crewman was not wearing a lifejacket."
    assert m.classify(one) == []
    many = "The lifejacket was not worn. A lifejacket should be worn. Lifejackets save lives."
    r = m.classify(many)
    assert [x["reason"] for x in r] == ["lifejackets-lsa"] and r[0]["basis"] == "text"


def test_taxonomy_slugs_unique_and_valid():
    slugs = [s for s, *_ in m.REASONS]
    assert len(slugs) == len(set(slugs))
    assert all(__import__("re").fullmatch(r"[a-z-]{1,40}", s) for s in slugs)


def test_heading_after_form_feed_and_long_text_needs_more_hits():
    t = "front matter\n\x0cSECTION 3 - CONCLUSIONS\n" + "The crew were fatigued after a long watch. " * 20 + "\nSECTION 4 - ACTION TAKEN\n"
    assert [r["reason"] for r in m.classify(t)] == ["fatigue"] and m.classify(t)[0]["basis"] == "conclusions"
    long_text = ("filler " * 3000 + "heavy weather. ") * 3
    assert m.classify(long_text) == []
