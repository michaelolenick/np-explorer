"""Lead sentences, noindex and sitemap rules for record pages (owner, 2026-12-11)."""
from pathlib import Path

from app import lead

ROOT = Path(__file__).resolve().parent.parent


def test_org_lead_sentence():
    data = {"org": {"name": "NORCO CIVIC ASSOCIATION", "ein": "721362424", "city": "NORCO", "state": "CA"},
            "headline": {"total_revenue": 78_900_000, "tax_year": 2025}}
    r = lead.org(data, [{"display_name": "Jane Roe", "total": 560372}], {"fed": [1]})
    s = r["sentence"]
    assert s.startswith("Norco Civic Association is a nonprofit in Norco, CA (EIN 72-1362424) that reported $78.9 million in revenue for 2025.")
    assert "Its highest-paid listed person is Jane Roe at $560,372." in s and "federal awards" in s
    assert r["title"].startswith("Norco Civic Association: $78.9 million revenue (2025)")


def test_fund_lead_sentence():
    d = {"latest": {"fund_name": "KELSO INVESTMENT ASSOCIATES VII, L.P.", "fund_type": "Private Equity Fund", "gav": 5445778.0, "year": 2024, "owners": 138},
         "adviser": {"business_name": "KELSO & COMPANY, L.P.", "city": "NEW YORK", "state": "NY"}}
    s = lead.fund(d)["sentence"]
    assert "VII" in s and "private equity fund managed by Kelso & Company, L.P. of New York, NY" in s and "$5.4 million" in s and "138 investors" in s


def test_no_double_period_and_no_data():
    assert lead._pack("A", "It ends here..", "x")["sentence"] == "It ends here."
    assert lead.fund({"latest": {}}) is None


def test_record_pages_are_not_noindex():
    for t in ("person", "org", "inventor", "trademark_owner", "ip_firm"):
        assert "noindex" not in (ROOT / "templates" / f"{t}.html").read_text(), t


def test_contractor_sitemap_uses_the_pages_canonical_id():
    from loader import sitemap
    kinds = {k.name: k for k in sitemap.all_kinds()[0]}
    sql = kinds["contractor"].sql
    assert "vendor_key" in sql and "DISTINCT ON" in sql
