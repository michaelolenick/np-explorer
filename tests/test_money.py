"""One money format everywhere (owner, 2026-12-30): app/fmt.py writes every amount."""
import re
from decimal import Decimal
from pathlib import Path

import pytest

from app import answer, boards, fmt, insights, linkedin, uk_charities

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("v,cur,want", [
    (4.6, "USD", "$4.60"), (Decimal("4.6000"), "USD", "$4.60"), (5, "USD", "$5.00"), (1234.5, "USD", "$1,234.50"), (-4.6, "USD", "-$4.60"),
    (1250, "GBP", "£1,250.00"), (3.2, "EUR", "€3.20"), (500, "JPY", "¥500"), (500.4, "JPY", "¥500"), (12.5, "CHF", "CHF 12.50"),
    (12.5, "cad", "CAD 12.50"), (7, "KWD", "KWD 7.000"), (1.005, "USD", "$1.01"), (0.0035, "USD", "$0.0035"), (0, "USD", "$0.00"), (None, "USD", "-")])
def test_price(v, cur, want):
    assert fmt.price(v, cur) == want


def test_totals():
    assert fmt.money(1234567) == "$1,234,567" and fmt.money(-5) == "-$5" and fmt.money(4.6) == "$4.60" and fmt.money(5.0) == "$5"
    assert fmt.money(1234567, "GBP") == "£1,234,567" and fmt.money(900, "CHF") == "CHF 900" and fmt.money(None) == "-"
    assert fmt.short(2e6) == "$2M" and fmt.short(1e9) == "$1B" and fmt.short(1.25e6, "GBP") == "£1.2M" and fmt.short(999_990_000) == "$1B"
    assert fmt.short_money(1.45e9) == "$1.45B" and fmt.short_money(2e6) == "$2M" and fmt.short_money(1.5e9) == "$1.50B" and fmt.short_money(412_345) == "$412K"
    assert fmt.short(2e9, units=fmt.WORDS) == "$2 billion" and fmt.short(-3.4e6, units=fmt.WORDS) == "-$3.4 million"


@pytest.mark.parametrize("text,want", [
    ("raised just $2 million, at $4.6 a share (SEC", "raised just $2 million, at $4.60 a share (SEC"), ("sold at $4.6.", "sold at $4.60."),
    ("priced at $5 a share", "priced at $5.00 a share"), ("$4 to $6 per share", "$4.00 to $6.00 per share"), ("$17 per ADS", "$17.00 per ADS"),
    ("$2 million a share", "$2 million a share"), ("$4.6M and $4.6 million and $1.2bn", "$4.6M and $4.6 million and $1.2bn"),
    ("$2.0M, $1.0 billion", "$2M, $1 billion"), ("between $0.5 and $1.1 million", "between $0.5 and $1.1 million"), ("$1.2-1.5M", "$1.2-1.5M"),
    ("$738,240.9 in contracts", "$738,240.90 in contracts"), ("cost $0.0 today", "cost $0 today"), ("$5.0 daily cap", "$5.00 daily cap"),
    ("$4.60, $1,234, $0.0031", "$4.60, $1,234, $0.0031"), ("£3.2 and €3.2 and CHF 12.5", "£3.20 and €3.20 and CHF 12.50"), ("¥500.0", "¥500"),
    ("$4.6250 a share", "$4.63 a share"), ("version 4.6 and 4.6%", "version 4.6 and 4.6%"), ("", "")])
def test_clean_money(text, want):
    assert fmt.clean_money(text) == want
    assert fmt.clean_money(want) == want


def test_insights():
    assert insights.fmt_cell(4.6, "price") == "$4.60" and insights.fmt_cell(1_200_000, "gbp") == "£1.2M"
    ins = {"hook": "{name} at {p_p}, income {income_m}", "currency": {"income": "GBP"}}
    assert insights.hook_for(ins, [{"name": "A", "p": 4.6, "income": 2_000_000.0}]) == "A at $4.60, income £2M"
    for i in insights.load_all():                  # a price is typed as a price, and a UK charity's money as pounds
        for key, label, kind, *_ in i["cols"]:
            assert not (kind == "money" and re.search(r"per share|price", label, re.I)), (i["slug"], label)
            assert not (kind == "money" and (i.get("currency") or {}).get(key, "USD") != "USD"), (i["slug"], label)


def test_foreign_amount_never_in_dollars():
    data = {"shown": {"US grants": "$12.5M", "UK income": "£1.2M"}, "rows": [{"tot": 12_500_000.0, "income": 1_200_000.0}]}
    assert answer.numbers_ok("got $12.5 million against £1.2 million", data)
    assert not answer.numbers_ok("got $12.5 million against $1.2 million", data)


def test_linkedin_and_boards():
    post, comment = linkedin.render_post({"items": [{"line": "at $4.6 a share", "cite": "SEC", "url": "/x", "question": "Raised $2.0M?", "detail": "$5 a share", "slug": "s"}]})
    assert "$4.60 a share" in post and "$5.00 a share" in comment and "$2M?" in comment
    assert boards.fmt(0.5, "cost") == "$0.50" and boards.fmt(1234, "gbp") == "£1,234" and boards.fmt(1234, "money") == "$1,234"
    assert uk_charities.gbp(1234) == "£1,234" and uk_charities.gbp(None) == "Not reported"


def test_no_other_formatter():
    """No page or module writes its own "$": {{ x | money }}, {{ x | price }}, fmt.money, fmt.price, fmt.short."""
    bad = []
    for p in [*ROOT.glob("app/**/*.py"), *ROOT.glob("templates/**/*.html")]:
        if p.name == "fmt.py":
            continue
        for n, line in enumerate(p.read_text().splitlines(), 1):
            line = re.sub(r"\$\{(?:\w+\.)?[A-Z_]+:,?(?:\.0f)?\}", "", line)            # a fixed whole threshold in a list's rules
            if re.search(r"\$\{[^}]*:[^}]*,\}|\$\{[^}]*:,?\.[01]f\}|\$\{:|\$\{\{ *\"(\{:,(\.[01]f)?\}|%\.[12]f)", line):
                bad.append(f"{p.relative_to(ROOT)}:{n} {line.strip()[:120]}")
    assert not bad, "\n".join(bad)
