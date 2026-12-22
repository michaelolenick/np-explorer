"""Tariffs: the parsers, the pages, the search hook and the freshness hold."""
import gzip

from app.freshness import tariff as fresh
from loader import tariff


def test_annual_rows_reads_text_and_numeric_rates():
    text = ("hts8|brief_description|mfn_ad_val_rate|mfn_specific_rate|col2_ad_val_rate|col2_specific_rate\n"
            "1012100|Horses|0|0|0.2|0\n72081015|Coils|0.155|0|9999.999999|0\n")
    rows = list(tariff.annual_rows(1997, text))
    assert rows[0][1] == "01012100" and rows[0][3] == "Free" and rows[0][6] == "20%"
    assert rows[1][3] == "15.5%" and rows[1][4] == 15.5 and rows[1][6] is None


def test_detail_rows_sums_fixed_width_and_skips_zero_months():
    def line(code, cty, con, duty, gen):
        s = bytearray(b"0" * 220)
        s[0:10], s[10:14] = code, cty
        s[73:88], s[103:118], s[178:193] = b"%15d" % con, b"%15d" % duty, b"%15d" % gen
        return bytes(s)
    agg = tariff.detail_rows([line(b"7208101500", b"5700", 100, 25, 100), line(b"7208101500", b"5700", 50, 5, 50),
                              line(b"7208101500", b"1220", 0, 0, 0)])
    assert agg == {(b"7208101500", b"5700"): [150, 0, 30, 150]}


def test_parse_exclusion_titles():
    g = tariff.parse("BIS-2018-0006", {"id": "BIS-2018-0006-151227", "title": "EXCLUSION GRANTED - Mirror Metals, Inc.  - Stainless Products - HTS 7219900020",
                                       "posted": "2019-06-20"})
    assert g[3] == "request" and g[4] == "granted" and g[6] == "Mirror Metals, Inc." and g[11] == "7219900020"
    o = tariff.parse("BIS-2018-0006", {"id": "x", "title": "BIS-2018-0006-3570 - Kanematsu USA Inc. - Stainless Products - HTS 7219210060 - Objection 1",
                                       "first": "Alissa", "last": "Chase", "org": "New Castle Stainless Plate, LLC"})
    assert o[3] == "objection" and o[5] == "BIS-2018-0006-3570" and o[8] == "New Castle Stainless Plate, LLC"
    # a person's own name is never stored as the objector
    p = tariff.parse("BIS-2018-0006", {"id": "y", "title": "BIS-2018-0006-3570 - Kanematsu USA Inc. - Stainless Products - HTS 7219210060 - Objection 2",
                                       "first": "Alissa", "last": "Chase"})
    assert p[8] is None


def test_codes_in_federal_register_text():
    got = tariff.codes_in("subheading 8471.30.01 and 7208.10.1500, heading 9903.88.03; phone 2025550100")
    assert {"84713001", "7208101500", "99038803"} <= got and "2025550100" not in got


def test_docket_check_holds_when_regulations_gov_has_newer(monkeypatch):
    import datetime as dt

    class R:
        status_code = 200

        def json(self):
            return {"data": [{"attributes": {"postedDate": "2020-01-02T00:00:00Z"}}]}
    monkeypatch.setattr(fresh.fetch, "get", lambda *a, **k: R())
    monkeypatch.setattr(fresh, "_as_of", lambda name: dt.date(2019, 6, 20))
    assert "after the newest loaded" in fresh.check([{}], {"sources": ["docket"]})[0]


def test_tariff_insights_name_their_checks():
    from app.insights_data.tariffs import INSIGHTS
    assert INSIGHTS and all(i["fresh"] and i["source"] for i in INSIGHTS)


def test_front_page_links_tariffs():
    html = open("templates/index.html").read()
    for path in ("/tariffs", "/tariffs/rates", "/tariffs/imports", "/tariffs/special", "/tariffs/exclusions"):
        assert f'"{path}"' in html


def test_hts_insights_hold_when_the_verified_file_is_old(monkeypatch):
    import datetime as dt

    class C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a):
            class R:
                def fetchone(self):
                    return {"as_of": dt.date(2026, 12, 22), "note": "verified: downloaded"}
            return R()
    monkeypatch.setattr(fresh.db, "conn", lambda: C())
    monkeypatch.setattr(fresh, "_today", lambda: dt.date(2027, 3, 1))
    assert "newer revision" in fresh.check([{"code": "01012100", "general": "Free"}], {"sources": ["hts"]})[0]


def test_chapter99_note_lists_are_read_with_their_headings():
    text = """                                   SUBCHAPTER III
20. (a)   For the purposes of heading 9903.88.01, products of China pay more.
   (b)    Heading 9903.88.01 applies to all products of China classified in the following 8-digit subheadings, except
          products granted an exclusion in heading 9903.88.05.
                   2845.90.01         8401.10.00
37.
   (a)    Headings 9903.76.01-9903.76.02 apply to the following articles:
                   4403               4407.11.00
"""
    rows = tariff.parse_notes(text)
    got = {(r[0], r[4]): r[2] for r in rows}
    assert got[("20", "28459001")] == ["9903.88.01"]
    assert got[("37", "44071100")] == ["9903.76.01", "9903.76.02"]


def test_annual_rates_read_both_file_layouts():
    old = "hts8|brief_description|mfn_text_rate\n01012100|Horses|Free\n"
    new = 'hts8,brief_description,mfn_text_rate\n"01012100","Horses, live","Free"\n'
    assert [r[1:4] for r in tariff.annual_rows(2016, old)] == [("01012100", "Horses", "Free")]
    assert [r[1:4] for r in tariff.annual_rows(2025, new)] == [("01012100", "Horses, live", "Free")]
