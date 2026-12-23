"""A person's pay for one year across every 990 that lists them, each paycheck counted once (2026-12-23).

Two ways one paycheck lands on many returns:
  1. Affiliates repeat it as pay "from related organizations" (Northwell: 125 returns, $5.2 billion for one CEO).
  2. Affiliates each report the very same dollars as their OWN pay (Volunteers of America: $685,700 on 10 returns).
So: OWN is what the filer itself says it paid; for a person (not a bank or firm, whose equal fees are separate fees) the same
exact amount on several returns of a year counts once unless it is a round thousand (equal $5,000 board fees are real); and the
year's pay is the larger of the OWN sum and the largest single return, which already includes related pay.

SQL fragments over people p, for a query grouped by person and year; `inst` is a boolean SQL expression (is an institution).
"""

FULL = "(coalesce(p.comp_org, 0) + coalesce(p.comp_related, 0) + coalesce(p.other_comp, 0))"
OWN_OTHER = "(CASE WHEN coalesce(p.comp_org, 0) > 0 OR coalesce(p.comp_related, 0) <= 0 THEN coalesce(p.other_comp, 0) ELSE 0 END)"
OWN = f"(coalesce(p.comp_org, 0) + {OWN_OTHER})"


def _once(expr: str, inst: str) -> str:
    each = f"({inst} OR mod({OWN}, 1000) = 0)"
    return f"(coalesce(sum({expr}) FILTER (WHERE {each}), 0) + coalesce(sum(DISTINCT {expr}) FILTER (WHERE NOT {each}), 0))"


def year(inst: str) -> dict[str, str]:
    """{comp_org, comp_related, other_comp, total}: aggregate expressions; the first three add up to total."""
    own, org = _once(OWN, inst), _once("coalesce(p.comp_org, 0)", inst)
    total = f"greatest({own}, max({FULL}))"
    return {"comp_org": org, "comp_related": f"({total} - {own})", "other_comp": f"({own} - {org})", "total": total}
