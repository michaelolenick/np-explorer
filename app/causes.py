"""Causes and their synonyms: which nonprofits work on "new mothers and their babies" when few use those exact words
(owner, 2026-12-23: a cause must also catch the field's other words and its NTEE codes).

GROUPS is curated. `starts` decides whether a question is about the group, `strong` words put an organization in it on
their own, `weak` ones only outside the listed NTEE codes (hospitals, colleges, child care, research), and `codes` add
organizations by NTEE code when their own text also mentions `with_code`. For causes that are not listed, the caller
gives the synonyms (find_funders' `keywords`).
"""
from __future__ import annotations

import re

GROUPS = {
    "maternal and infant health": {
        "starts": re.compile(
            r"\b(matern\w*|(pre|post|ante|peri|neo)-?natal\w*|post-?partum|doulas?|midwi\w+|breast-?feed\w*|lactation|"
            r"newborns?|infants?|infancy|diapers?|pregnan\w+|childbirth|birth\s?(workers?|centers?|justice)|home[\s-]visit\w*|"
            r"(new|expectant|expecting|young|teen|single)\s+(mothers?|moms?|mums?|parents?)|"
            r"(mothers?|moms?|mums?)\b.{0,30}\b(bab(y|ies)|infants?|newborns?)|bab(y|ies)\b.{0,30}\b(mothers?|moms?|mums?))\b", re.I),
        "strong": "maternal | maternity | prenatal | postnatal | postpartum | perinatal | antenatal | doula | midwife | "
                  "midwifery | breastfeed | breastfeeding | lactation | childbirth | (new <-> mother) | (new <-> mom) | "
                  "(expectant <-> mother) | (expectant <-> parent) | (expecting <-> mother) | (pregnant <-> woman) | "
                  "(pregnant <-> mother) | (mother <2> baby) | (mother <2> infant) | (mom <2> baby) | (healthy:A <-> start:A) | "
                  "(healthy <-> birth) | (birth <-> justice) | (birth <-> center) | (nurse <-> family <-> partnership) | "
                  "(infant <-> mortality) | (infant <-> mental) | (premature <-> birth) | (diaper <-> bank)",
        "weak": "(infant | newborn | neonatal | diaper | preemie | (home <-> visit)) & "
                "!((day <-> care) | daycare | (child <-> care) | childcare | preschool | adolescent | adult)",
        "strong_not": "^(E2[0-4]|E3[0-2]|E11|E12|B4|B5|K31)", "weak_not": "^(P33|B|D|E2[0-4]|E3[0-2]|E11|E12|Z|X|C|K)",
        "codes": ["E40", "P45"],
        "with_code": "mother | mom | baby | infant | newborn",
        "words": ["maternal", "prenatal", "postnatal", "postpartum", "perinatal", "doula", "midwife", "breastfeeding", "lactation",
                  "infant", "newborn", "diaper bank", "home visiting", "NTEE E40, P45"],
    },
}


def match(text: str) -> str | None:
    """The curated group a question or a mission is about."""
    return next((name for name, g in GROUPS.items() if g["starts"].search(text or "")), None)


def condition(group: str, params: dict) -> str:
    """SQL over org_profile p for the group's organizations; adds its parameters to `params`."""
    g = GROUPS[group]
    params.update(c_strong=g["strong"], c_weak=g["weak"], c_snot=g["strong_not"], c_wnot=g["weak_not"], c_codes=g["codes"],
                  c_with=g["with_code"])
    return """((p.doc @@ to_tsquery('english', %(c_strong)s) AND (coalesce(p.ntee_code, '') !~ %(c_snot)s
                    OR to_tsvector('english', p.name) @@ to_tsquery('english', %(c_strong)s)))
               OR (p.doc @@ to_tsquery('english', %(c_weak)s) AND coalesce(p.ntee_code, '') !~ %(c_wnot)s)
               OR (p.ntee_code = ANY(%(c_codes)s) AND p.doc @@ to_tsquery('english', %(c_with)s)))"""
