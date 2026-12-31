"""Jinja filters."""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal


# --- money: the one place an amount is written (owner, 2026-12-30) ------------------------------------------
# Every page, post, email and report goes through these. A price, or an amount per share, always has its currency's
# decimals ($4.60, £3.20, ¥500, CHF 12.50); a total is whole ($1,234,567) or short ($2M, $1.5 billion). An amount
# that isn't in dollars never gets a $: pass its ISO code. tests/test_money.py fails on a hand-made "$" anywhere else.

SYMBOLS = {"USD": "$", "GBP": "\u00a3", "EUR": "\u20ac", "JPY": "\u00a5"}      # any other currency: its code and a space
DECIMALS = {**dict.fromkeys("JPY KRW VND CLP ISK XAF XOF XPF PYG UGX RWF KMF GNF DJF BIF VUV".split(), 0),
            **dict.fromkeys("BHD KWD OMR JOD TND IQD LYD".split(), 3)}
LETTERS = ((1e12, "T", 1), (1e9, "B", 1), (1e6, "M", 1), (1e3, "K", 1))
WORDS = ((1e9, " billion", 1), (1e6, " million", 1))
SUMMARY = ((1e9, "B", 2), (1e6, "M", 1), (1e3, "K", 0))
SMALL = 1000            # under this, an amount that isn't whole keeps its cents


def _signed(negative: bool, digits: str, currency: str | None) -> str:
    code = (currency or "USD").strip().upper()
    return ("-" if negative else "") + (SYMBOLS.get(code) or code + " ") + digits


def decimals(currency: str | None = "USD") -> int:
    return DECIMALS.get((currency or "USD").strip().upper(), 2)


def price(v, currency: str | None = "USD", none: str = "-") -> str:
    """A price or an amount per share: $4.60, $1,250.00, £3.20, ¥500, CHF 12.50. Under a cent it keeps four
    decimals ($0.0035), which would otherwise read $0.00."""
    if v is None or v == "":
        return none
    v = Decimal(str(v))
    d = decimals(currency)
    if d and 0 < abs(v) < Decimal("0.01"):
        d = 4
    return _signed(v < 0, f"{abs(v).quantize(Decimal(1).scaleb(-d), ROUND_HALF_UP):,}", currency)


def money(v, currency: str | None = "USD", none: str = "-") -> str:
    """A total, in full: $1,234,567. An amount under 1,000 that isn't whole keeps its cents ($4.60, never $4)."""
    if v is None or v == "":
        return none
    v = Decimal(str(v))
    if abs(v) < SMALL and v != v.to_integral_value():
        return price(v, currency)
    n = int(v.quantize(Decimal(1), ROUND_HALF_UP))
    return _signed(n < 0, f"{abs(n):,}", currency)


def money_nr(v) -> str:
    """Money, or Not reported for a blank (never $0 for something not published)."""
    return money(v, none="Not reported")


def short(v, currency: str | None = "USD", units=LETTERS, floor: float = 0, none: str = "-") -> str:
    """A total, shortened: $1.5M, $2M, $1.2 billion, £250K. Below the smallest unit (or `floor`), in full."""
    if v is None or v == "":
        return none
    a = abs(float(v))
    for i, (size, unit, digits) in enumerate(units):
        if a >= max(size, floor):
            if i and round(a / size, digits) * size >= units[i - 1][0]:         # $999,990,000 is $1B, not $1,000M
                size, unit, digits = units[i - 1]
            n = f"{a / size:,.{digits}f}"
            return _signed(float(v) < 0, (n.rstrip("0").rstrip(".") if n.endswith((".0", ".00")) else n) + unit, currency)
    return money(v, currency)


def short_money(v, currency: str | None = "USD") -> str:
    """$155.7M, $8.1M, $1.45B, $412K: for one-line summaries."""
    return short(v, currency, SUMMARY)


def money_words(v, currency: str | None = "USD") -> str:
    """$2 billion, $1.4 million."""
    return short(v, currency, WORDS)


_CODES = "USD|GBP|EUR|JPY|CHF|CAD|AUD|NZD|HKD|SGD|CNY|RMB|INR|KRW|SEK|NOK|DKK|PLN|CZK|HUF|ILS|MXN|BRL|ZAR|TRY|AED|SAR|TWD|THB"
_CUR = rf"(?:[$\u00a3\u20ac\u00a5]|\b(?:{_CODES})\s)"
_UNIT = r"(?:[\s\u00a0-]?(?:trillion|billion|million|thousand|bn|mn|tn)\b|[\s\u00a0]?[KMBT]\b|[km]\b)"
_PER = r"[\s\u00a0-](?:a|an|per|each)[\s\u00a0-](?:ordinary |common |class [a-c] )?(?:share|ADS|ADR|unit|warrant|depositary share)\b"
_AMOUNT = re.compile(rf"(?P<cur>{_CUR})(?P<n>\d{{1,3}}(?:,\d{{3}})+|\d+)(?P<dec>\.\d+)?(?![\d,]*\d)(?!\.\d)(?P<unit>{_UNIT})?")
_RANGE_UNIT = re.compile(rf"\s?(?:to|and|or|-|\u2013)\s?{_CUR}?[\d,]+(?:\.\d+)?{_UNIT}", re.I)
_RANGE_PER = re.compile(rf"(?:\s?(?:to|and|or|-|\u2013)\s?{_CUR}?[\d,]+(?:\.\d+)?)?{_PER}", re.I)


def clean_money(text: str) -> str:
    """Amounts in text written by a model or put together by hand, in the same form: "$4.6 a share" is "$4.60 a share",
    "$5 a share" is "$5.00 a share", "$2.0M" is "$2M". "$4.6M", "$1.2 million" and "$0.5 to $1.1 million" stay."""
    def one(m):
        cur, n, dec, unit = m["cur"], m["n"], m["dec"] or "", m["unit"] or ""
        rest = text[m.end():]
        if unit:
            return cur + n + ("" if dec and not dec.strip(".0") else dec) + unit
        if _RANGE_UNIT.match(rest):
            return m[0]
        d = 0 if cur.strip() in ("\u00a5", "JPY", "KRW") else 2
        if not dec:
            return f"{cur}{n}.00" if d and _RANGE_PER.match(rest) else m[0]
        if n == "0" and not dec.strip(".0"):
            return cur + ("0.00" if d and len(dec) == 3 else "0")
        v = Decimal(n.replace(",", "") + dec)
        if len(dec) > 3 and v < 1:                    # $0.0031 a question
            return m[0]
        return f"{cur}{v.quantize(Decimal(1).scaleb(-d), ROUND_HALF_UP):,}"
    return _AMOUNT.sub(one, text) if text else text or ""


def num(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float) or hasattr(v, "is_integer"):
        f = float(v)
        return f"{int(f):,}" if f.is_integer() else f"{f:,.1f}"
    return f"{int(v):,}"


def ein(v) -> str:
    v = str(v or "")
    return f"{v[:2]}-{v[2:]}" if len(v) == 9 else v


def years(a, b) -> str:
    if not a:
        return "-"
    return str(a) if a == b or not b else f"{a}-{b}"


_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def humanize(tag: str) -> str:
    """CYTotalRevenueAmt -> "CY Total Revenue Amt"."""
    return _CAMEL.sub(" ", tag)


def website_url(v) -> str | None:
    if not v:
        return None
    v = v.strip()
    return v if re.match(r"^https?://", v, re.I) else "http://" + v


def year_ranges(years) -> str:
    """[2015, 2016, 2017, 2019] -> "2015-2017, 2019"."""
    ys = sorted({int(y) for y in years or [] if y is not None})
    out, i = [], 0
    while i < len(ys):
        j = i
        while j + 1 < len(ys) and ys[j + 1] == ys[j] + 1:
            j += 1
        out.append(str(ys[i]) if i == j else f"{ys[i]}-{ys[j]}")
        i = j + 1
    return ", ".join(out)


def current_year() -> int:
    """Today's year. Templates call it per render, so it rolls over without an app restart."""
    return date.today().year


def propublica_filing(ein, object_id) -> str:
    """ProPublica's rendering of the entire original e-filed return."""
    return f"https://projects.propublica.org/nonprofits/organizations/{int(ein)}/{object_id}/full"


# Payroll source addresses that are gone, need a login, or were never a page a person can open: the page that replaced them, or "" (no link).
SOURCE_PAGES = {"https://opendataphilly.org/datasets/employee-earnings/": "https://opendataphilly.org/datasets/city-employee-earnings/",
                "https://data.wa.gov/api/views/y3ds-rkew/rows.csv?accessType=DOWNLOAD": "https://fiscal.wa.gov/Staffing/Salaries",
                "https://nevada.payroll.socrata.com/": ""}


def source_page(url: str | None) -> str:
    """The address of a source as a link that opens: notes after it are cut off, and a data call becomes the site it belongs to."""
    url = (url or "").strip().split(" ")[0]
    if "/wp-json/" in url:
        url = url.split("/wp-json/")[0] + "/"
    return SOURCE_PAGES.get(url, url)


FILTERS = {"source_page": source_page, "money_nr": money_nr, "money": money, "price": price, "money_words": money_words, "short_money": short_money, "num": num, "ein": ein, "years": years, "year_ranges": year_ranges, "humanize": humanize,
           "website_url": website_url}
