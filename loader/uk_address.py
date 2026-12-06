"""One canonical key for a UK registered-office address, so spelling variants count as the same place.

Companies House stores each address as typed by the filer. At 71-75 Shelton Street alone there are dozens of spellings:
"71-75", "71 - 75", "71 -75", "71-75," , "71 SHELTON STREET", "71-75 71-75 SHELTON STREET", "COVENT GARDEN" vs "CONVENT GARDEN",
the street name repeated on line 2, a care-of company in front. address_key() folds them to one string.

Rules (all deliberate, all tested in tests/test_uk_address.py):
  * case, accents, runs of whitespace and punctuation (commas, full stops, dashes, en and em dashes) are ignored
  * a house-number range "71 - 75", "71-75", "71–75" is one token "71-75"
  * ST/STREET, RD/ROAD, AVE/AVENUE, LN/LANE, SQ/SQUARE, PL/PLACE, DR/DRIVE, CT/COURT, TER/TERRACE, GDNS/GARDENS fold to the long form
  * a word repeated back to back ("71-75 71-75 SHELTON STREET") is kept once
  * the postcode is compared without its space; the key starts with the postcode so one postcode = one building
  * the town is NOT part of the key: filers write London, Covent Garden or Convent Garden for the same door
"""
from __future__ import annotations

import re
import unicodedata

_ABBR = {"ST": "STREET", "RD": "ROAD", "AVE": "AVENUE", "AV": "AVENUE", "LN": "LANE", "SQ": "SQUARE", "PL": "PLACE", "DR": "DRIVE",
         "CT": "COURT", "TER": "TERRACE", "GDNS": "GARDENS", "GDN": "GARDEN", "CRES": "CRESCENT", "HSE": "HOUSE", "BLVD": "BOULEVARD"}
_DASHES = "‐‑‒–—―−"
_RANGE = re.compile(r"\b(\d+[A-Z]?)\s*-\s*(\d+[A-Z]?)\b")
_SPLIT_RANGE = re.compile(r"\b(\d+)\s+(\d+)(?=\s+[A-Z])")


def norm_postcode(pc: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (pc or "").upper())


def _clean(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).upper()
    for d in _DASHES:
        s = s.replace(d, "-")
    s = re.sub(r"[,.;:'\"()/\\]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _RANGE.sub(r"\1-\2", s)
    return s


def address_key(address1: str | None, address2: str | None = None, postcode: str | None = None) -> str:
    """Canonical key, e.g. address_key('71 - 75 Shelton St,', 'Covent Garden', 'WC2H 9JQ') == 'WC2H9JQ|71-75 SHELTON STREET COVENT GARDEN'.
    Words are de-duplicated back to back only, so '71-75 SHELTON STREET SHELTON STREET' folds but real repeats elsewhere stay."""
    words: list[str] = []
    for w in _clean(f"{address1 or ''} {address2 or ''}").split():
        w = _ABBR.get(w, w)
        if words and words[-1] == w:
            continue
        words.append(w)
    # "SHELTON STREET COVENT GARDEN SHELTON STREET": the street repeated on line 2 after another phrase is dropped
    text = " ".join(words)
    m = re.search(r"((?:\S+ ){0,2}STREET)\b(.*?)\b\1\b", text)
    if m:
        text = (text[:m.end(1)] + m.group(2) + text[m.end():]).strip()
    text = re.sub(r"\s+", " ", text).strip()
    return f"{norm_postcode(postcode)}|{text}"


_STREET_WORDS = "STREET|ROAD|AVENUE|LANE|SQUARE|PLACE|DRIVE|COURT|TERRACE|GARDENS|GARDEN|CRESCENT|WAY|CLOSE|BOULEVARD"
_BUILDING = re.compile(r"(?<![A-Z0-9-])(\d+[A-Z]?(?:-\d+[A-Z]?)?) ((?:[A-Z]+ ){0,2}(?:" + _STREET_WORDS + r"))\b")


def building_key(address1: str | None, address2: str | None = None, postcode: str | None = None) -> str:
    """Postcode + house number (or range) + street name. Drops the locality line ("Covent Garden", "London"), a care-of company
    in front and repeats, so every spelling of one door counts once. Falls back to address_key() when no number+street is found.
    This is the key for "how many companies are registered at this address"."""
    full = address_key(address1, address2, postcode)
    pc, _, text = full.partition("|")
    m = _BUILDING.search(text)
    return f"{pc}|{m.group(1)} {m.group(2)}" if m else full


def same_address(a: tuple, b: tuple) -> bool:
    return address_key(*a) == address_key(*b)
