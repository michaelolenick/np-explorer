"""Home-page insights: specific, surprising finds that name real entities (owner, 2026-11-28).

Each insight is a hand-written SQL query over the cross-referenced tables (app/insights_data/*.py), not a generic
"who is biggest" question. Every night (app.ideas.refresh -> build_pool) each one is run; it ships only when it
returns at least `min_rows` real rows. The result is stored (insight_runs), a hook line is written from the top
row, and the insight is added to that night's pool (home_ideas, intent {"intent": "insight", "slug": ...}).
A click opens /insight/<slug>, which shows the stored rows (never runs SQL on a page view), every entity linked.

An insight is a dict:
  slug   short unique id          theme  one of THEMES (app/ideas.py)
  hook   the link text; str.format over the top row's columns. A numeric column x is also available as {x_m}
         ($1.2M style), and {n} is the row count. Concrete, a little provocative, no accusations.
  title  page heading             why  one sentence under the heading: why this is odd
  sql    one SELECT, ORDER BY + LIMIT (at most 25 rows)
  cols   [(key, label, fmt, link)]: fmt text|money|int|pct|date|year, link None or a path like "/org/{ein}"
         (format string over the row). Columns in sql that are not in cols are only used for links and the hook.
  min_rows  default 5
"""

from __future__ import annotations

import datetime as dt
import html
import importlib
import json
import logging
import pkgutil
import re
import time

from app import db, freshness

log = logging.getLogger("np.insights")

MIN_ROWS = 5
MAX_ROWS = 25
TIMEOUT_MS = 150_000
DOMAINS_PKG = "app.insights_data"


def money(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    a = abs(v)
    sign = "-" if v < 0 else ""
    for lim, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= lim:
            x = a / lim
            return f"{sign}${x:.1f}{suf}".replace(".0" + suf, suf)
    return f"{sign}${a:,.0f}"


class _Row(dict):
    """format_map helper: unknown keys render empty instead of raising."""
    def __missing__(self, k):
        return ""


def load_all() -> list[dict]:
    """Every insight in app/insights_data/*.py (list INSIGHTS), in module then file order; slugs must be unique."""
    pkg = importlib.import_module(DOMAINS_PKG)
    out, seen = [], set()
    for m in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
        mod = importlib.import_module(f"{DOMAINS_PKG}.{m.name}")
        for ins in getattr(mod, "INSIGHTS", []):
            if ins["slug"] in seen:
                raise ValueError(f"duplicate insight slug {ins['slug']}")
            seen.add(ins["slug"])
            out.append({**ins, "domain": m.name})
    return out


def _clean(v):
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()[:10]
    if hasattr(v, "as_tuple"):               # Decimal
        return float(v)
    return v


def hook_for(ins: dict, rows: list[dict]) -> str:
    r = _Row({k: ("" if v is None else v) for k, v in rows[0].items()})
    for k, v in list(r.items()):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            r[k + "_m"] = money(v)
            r[k + "_n"] = f"{v:,.0f}"
    r["n"] = len(rows)
    text = ins["hook"].format_map(r)
    text = re.sub(r"\b1 (owner|investor|employee)s\b", r"1 \1", text)
    return re.sub(r"\s+", " ", text).strip()


def query(ins: dict) -> list[dict]:
    sql = ins["sql"].strip().rstrip(";")
    if not re.match(r"(?is)^(with|select)\b", sql):
        raise ValueError("not a SELECT")
    with db.conn() as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(f"SET LOCAL statement_timeout = {int(TIMEOUT_MS)}")
            rows = conn.execute(sql).fetchall()
    return [{k: _clean(v) for k, v in dict(r).items()} for r in rows][:MAX_ROWS]


def cleared_rows(ins: dict) -> freshness.Cleared:
    """The insight's rows after the freshness gate. A family that loads newer filings while checking (Form ADV) gets
    one rerun of the query, so the newer figures are used rather than dropped."""
    def once():
        return freshness.gate(query(ins), source=ins.get("source", ""), checks=ins.get("fresh") or [],
                              verb=ins.get("verb", "filed"))
    got = once()
    if got.held and any(name == "adv" for name, _ in ins.get("fresh") or []):
        from loader import adv_current
        adv_current.refresh_views()
        got = once()
    return got


def run_one(ins: dict, store: bool = True) -> dict:
    """Run one insight. {ok, n, rows, hook, error, seconds}. A failed or thin insight is stored with ok = false."""
    t0 = time.time()
    res = {"slug": ins["slug"], "ok": False, "n": 0, "rows": [], "hook": None, "error": None, "held": None}
    try:
        if ins.get("held"):                       # declared unverifiable: never run, never published
            res["held"] = res["error"] = ins["held"]
            raise freshness.Held(ins["held"])
        got = cleared_rows(ins)
        rows = got.rows
        res["n"], res["rows"] = len(rows), rows
        if got.held:
            why = got.held[0][1]
            if store:
                freshness.record_hold("insight", ins["slug"], f"{len(got.held)} row(s) held: {why}",
                                      str(got.held[0][0].get(ins["cols"][0][0], "")))
        if len(rows) >= ins.get("min_rows", MIN_ROWS):
            res["hook"] = f"{hook_for(ins, rows)} ({rows[0]['cite']})"
            res["ok"] = True
        elif got.held:
            res["held"] = res["error"] = f"held: {got.held[0][1]}"
        else:
            res["error"] = f"only {len(rows)} rows"
    except freshness.Held as e:
        if store:
            freshness.record_hold("insight", ins["slug"], str(e))
    except Exception as e:  # noqa: BLE001 - one bad query never stops the night
        res["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        res["held"] = "held: the source check could not be run"
        log.exception("insight %s", ins["slug"])
    res["seconds"] = round(time.time() - t0, 1)
    if store:
        cols = [list(c) for c in ins["cols"]] + [["cite", "Source and date", "text", None]]
        with db.conn() as conn:
            _columns(conn)
            conn.execute("""INSERT INTO insight_runs (slug, theme, title, hook, why, cols, rows, n, ok, error, ran, seconds, held,
                                                      checked)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now(), %s, %s, now())
                            ON CONFLICT (slug) DO UPDATE SET theme=excluded.theme, title=excluded.title,
                              hook=excluded.hook, why=excluded.why, cols=excluded.cols, rows=excluded.rows, n=excluded.n,
                              ok=excluded.ok, error=excluded.error, ran=excluded.ran, seconds=excluded.seconds,
                              held=excluded.held, checked=excluded.checked""",
                         (ins["slug"], ins.get("theme"), ins.get("title") or ins["slug"], res["hook"], ins.get("why"),
                          json.dumps(cols), json.dumps(res["rows"], default=str),
                          res["n"], res["ok"], res["error"], res["seconds"], res["held"]))
    return res


def run_all(only: list[str] | None = None, status=log.info, store: bool = True) -> list[dict]:
    out = []
    for ins in load_all():
        if only and ins["slug"] not in only and ins["domain"] not in only:
            continue
        r = run_one(ins, store=store)
        r["domain"], r["theme"] = ins["domain"], ins.get("theme")
        status(f"{'ok  ' if r['ok'] else 'FAIL'} {ins['domain']}/{ins['slug']} n={r['n']} {r['seconds']}s "
               f"{r['hook'] or r['error']}")
        out.append(r)
    return out


_COLUMNS_DONE = False


def _columns(conn) -> None:
    global _COLUMNS_DONE
    if not _COLUMNS_DONE:
        have = conn.execute("""SELECT count(*) AS n FROM information_schema.columns WHERE table_name = 'insight_runs'
                               AND column_name IN ('held', 'checked')""").fetchone()
        if (have["n"] if isinstance(have, dict) else have[0]) < 2:
            conn.execute("ALTER TABLE insight_runs ADD COLUMN IF NOT EXISTS held text, "
                         "ADD COLUMN IF NOT EXISTS checked timestamptz")
        _COLUMNS_DONE = True


CLEAR_HOURS = 6


def get_run(slug: str, cleared_only: bool = True) -> dict | None:
    """A stored run. cleared_only (every publisher): it passed the gate within the last CLEAR_HOURS. The insight page
    passes False to show the hold notice (and never the rows) for one that didn't."""
    try:
        with db.conn() as conn:
            r = conn.execute("""SELECT *, ok AND checked > now() - make_interval(hours => %s) AS cleared
                                FROM insight_runs WHERE slug = %s""", (CLEAR_HOURS, slug)).fetchone()
    except Exception:  # noqa: BLE001 - including a table without the gate's columns: nothing is cleared
        return None
    if not r or (cleared_only and not r["cleared"]):
        return None
    return dict(r)


def cleared_hooks(slugs: list[str]) -> dict[str, str]:
    """{slug: current hook} for the slugs that may be published now. Anything missing is held."""
    out = {}
    for slug in set(slugs):
        run = get_run(slug)
        if run:
            out[slug] = run["hook"]
    return out


def verify(slugs: list[str], status=log.info) -> dict[str, str]:
    """Check the sources again, right before publishing: reruns each insight through the gate, then cleared_hooks."""
    by = {i["slug"]: i for i in load_all()}
    for slug in dict.fromkeys(slugs):
        if slug in by:
            r = run_one(by[slug])
            status(f"freshness: {slug}: {'cleared' if r['ok'] else r['held'] or r['error']}")
    return cleared_hooks(slugs)


def link_for(link: str | None, row: dict) -> str | None:
    if not link:
        return None
    try:
        return link.format_map(_Row({k: ("" if v is None else v) for k, v in row.items()}))
    except Exception:  # noqa: BLE001
        return None


def fmt_cell(v, fmt: str) -> str:
    if v is None or v == "":
        return ""
    try:
        if fmt == "money":
            return money(v)
        if fmt == "int":
            return f"{float(v):,.0f}"
        if fmt == "pct":
            return f"{float(v):,.0f}%"
        if fmt == "year":
            return str(int(float(v)))
    except (TypeError, ValueError):
        pass
    return str(v)


def page_rows(run: dict) -> tuple[list[dict], list[list[dict]]]:
    """(column headings, rows of cells {text, url}) for the /insight page."""
    cols = run["cols"] if isinstance(run["cols"], list) else json.loads(run["cols"])
    heads = [{"label": c[1], "num": c[2] in ("money", "int", "pct")} for c in cols]
    rows = run["rows"] if isinstance(run["rows"], list) else json.loads(run["rows"])
    body = [[{"text": fmt_cell(r.get(c[0]), c[2]), "url": link_for(c[3], r) if len(c) > 3 else None,
              "num": c[2] in ("money", "int", "pct")} for c in cols] for r in rows]
    return heads, body


def build_pool(pool: dt.date, status=log.info) -> int:
    """Run every insight, store the results, and put the ones that worked into tonight's pool (home_ideas)."""
    results = run_all(status=status)
    with db.conn() as conn:                                   # insights taken out of the files leave no stale pages
        conn.execute("DELETE FROM insight_runs WHERE NOT (slug = ANY(%s))", ([i["slug"] for i in load_all()],))
    ok = [r for r in results if r["ok"]]
    with db.conn() as conn:
        with conn.transaction():
            conn.execute("DELETE FROM home_ideas WHERE pool = %s", (pool,))
            for r in ok:
                conn.execute("INSERT INTO home_ideas (question, intent, pool) VALUES (%s, %s, %s)",
                             (r["hook"], json.dumps({"intent": "insight", "slug": r["slug"], "theme": r["theme"],
                                                          "domain": r["domain"]}), pool))
    status(f"insights: {len(ok)} of {len(results)} in tonight's pool")
    return len(ok)


if __name__ == "__main__":
    import sys
    db.pool.open(wait=True)
    args = sys.argv[1:]
    if args and args[0] == "test":              # python -m app.insights test [domain|slug ...]: run, print, store
        for r in run_all(args[1:] or None, status=print, store=True):
            if r["rows"]:
                print("    sample:", json.dumps(r["rows"][0], default=str)[:300])
    elif args == ["check"]:                       # cron, every 4 hours: ask the sources again (app/freshness)
        run_all(status=print)
    elif args == ["list"]:
        for i in load_all():
            print(i["domain"], i["slug"])
