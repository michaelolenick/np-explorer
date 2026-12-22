"""Current private-fund figures from each adviser's latest Form ADV on IAPD (Schedule D section 7.B.(1)).

The SEC's bulk per-fund files stop at December 2024 (loader/adv.py). When an adviser has filed since, this reads the
private-fund section of the current filing and uses those figures instead.

  adv_current_advisers  one row per adviser checked: IAPD's latest filing date, the date of the filing loaded, status
                        ok (current filing parsed) | bulk (nothing newer than the bulk data) | gone (no filing on
                        IAPD) | error
  adv_current_funds     the funds on that current filing
  adv_funds_now         (materialized) one row per fund: current filing first, else the latest bulk year; `filed` is
                        the date of the filing the row comes from; `verified` means no newer filing is known to exist
  adv_fund_years        (view) one row per fund per year, bulk plus current, each with its filing date

Fair access: one request at a time per host through loader/fetch.py (declared User-Agent with a contact, well under
the SEC's 10 requests a second); each filing is archived once and fetched again only when IAPD shows a newer date.

Usage: python -m loader.adv_current priority | all | views | crd CRD ...
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import sys
from pathlib import Path

from loader import db
from loader import fetch as polite

log = logging.getLogger("np.adv_current")
API = "https://api.adviserinfo.sec.gov/search/firm/{crd}"
PDF = "https://reports.adviserinfo.sec.gov/reports/ADV/{crd}/PDF/{crd}.pdf"
RAW = Path("/bulk/adv/current" if Path("/bulk").is_dir() else "/data/raw/adv/current")
TYPES = ["Hedge Fund", "Liquidity Fund", "Private Equity Fund", "Real Estate Fund", "Securitized Asset Fund",
         "Venture Capital Fund", "Other Private Fund"]
FUND_MARK = "Information About the Private Fund"

SCHEMA = """
CREATE TABLE IF NOT EXISTS adv_current_advisers (crd text PRIMARY KEY, latest_filed date, loaded_filed date,
    checked timestamptz NOT NULL DEFAULT now(), funds int, status text NOT NULL, error text);
CREATE TABLE IF NOT EXISTS adv_current_funds (crd text NOT NULL, fund_id text NOT NULL, fund_name text NOT NULL,
    state text, country text, fund_type text, gav numeric, min_investment numeric, owners int, master_fund boolean,
    feeder_fund boolean, filed date NOT NULL, PRIMARY KEY (crd, fund_id));
"""

VIEWS = """
CREATE MATERIALIZED VIEW IF NOT EXISTS adv_funds_now AS
WITH bulk AS (SELECT DISTINCT ON (f.fund_id) f.*, x.submitted FROM adv_funds f JOIN adv_filings x USING (filing_id)
              WHERE f.fund_id IS NOT NULL ORDER BY f.fund_id, f.year DESC, x.submitted DESC, f.gav DESC NULLS LAST),
u AS (SELECT c.fund_id, c.crd, c.fund_name, c.state, c.country, c.fund_type, c.gav, c.min_investment, c.owners,
             c.master_fund, c.feeder_fund, c.filed, true AS current, true AS verified
      FROM adv_current_funds c JOIN adv_current_advisers a ON a.crd = c.crd AND a.status = 'ok'
      UNION ALL
      SELECT b.fund_id, b.crd, b.fund_name, b.state, b.country, b.fund_type, b.gav, b.min_investment, b.owners,
             b.master_fund, b.feeder_fund, b.submitted, false, coalesce(a.status = 'bulk', false)
      FROM bulk b LEFT JOIN adv_current_advisers a ON a.crd = b.crd
      WHERE coalesce(a.status, '') NOT IN ('ok', 'gone'))
SELECT DISTINCT ON (fund_id) *, extract(year FROM filed)::int AS year FROM u
ORDER BY fund_id, current DESC, filed DESC;
CREATE UNIQUE INDEX IF NOT EXISTS adv_funds_now_id ON adv_funds_now (fund_id);
CREATE INDEX IF NOT EXISTS adv_funds_now_crd ON adv_funds_now (crd);
CREATE OR REPLACE VIEW adv_fund_years AS
SELECT f.fund_id, f.crd, f.year, f.fund_name, f.state, f.country, f.fund_type, f.gav, f.min_investment, f.owners,
       f.master_fund, f.feeder_fund, x.submitted AS filed
FROM adv_funds f JOIN adv_filings x USING (filing_id)
UNION ALL
SELECT c.fund_id, c.crd, extract(year FROM c.filed)::int, c.fund_name, c.state, c.country, c.fund_type, c.gav,
       c.min_investment, c.owners, c.master_fund, c.feeder_fund, c.filed
FROM adv_current_funds c JOIN adv_current_advisers a ON a.crd = c.crd AND a.status = 'ok';
"""


def setup() -> None:
    with db.connect() as conn:
        conn.execute(SCHEMA)
        conn.commit()
        conn.execute(VIEWS)
        conn.commit()


def refresh_views() -> None:
    with db.connect(autocommit=True) as conn:
        conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY adv_funds_now")
        conn.execute("ANALYZE adv_funds_now")


# --- IAPD ----------------------------------------------------------------------------------------------------
def latest_filed(crd: str, interactive: bool = False) -> dt.date | None:
    """The date of the adviser's latest Form ADV on IAPD; None when IAPD shows no filing."""
    r = polite.get(API.format(crd=int(crd)), timeout=60, interactive=interactive)
    if r.status_code != 200:
        raise IOError(f"IAPD {crd}: HTTP {r.status_code}")
    hits = r.json().get("hits", {}).get("hits", [])
    if not hits:
        return None
    info = json.loads(hits[0]["_source"]["iacontent"]).get("basicInformation", {})
    m = re.match(r"(\d+)/(\d+)/(\d{4})", info.get("advFilingDate") or "")
    return dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2))) if m else None


def download_pdf(crd: str, status=log.info) -> Path:
    dest = RAW / f"adv-{int(crd)}.pdf"
    polite.download(PDF.format(crd=int(crd)), dest, source=f"adv_iapd/{int(crd)}", force=True, timeout=900, status=status)
    if not dest.exists() or dest.read_bytes()[:4] != b"%PDF":
        raise IOError(f"IAPD {crd}: no PDF")
    return dest


# --- the PDF -------------------------------------------------------------------------------------------------
def cover_date(first_page: str) -> dt.date:
    """The filing's own date, printed with its time on the cover ("12/14/2026 6:53:17 PM")."""
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+\d{1,2}:\d\d:\d\d\s*[AP]M", first_page)
    if not m:
        raise ValueError("no filing date on the Form ADV cover page")
    return dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))


def _checked(img) -> bool:
    """A radio button is ticked when the middle of its circle is dark. The circle sits in the lower part of its image."""
    pic = img.get_bitmap().to_pil().convert("L")
    w, h = pic.size
    cy = round(h * 0.67)
    px = [pic.getpixel((x, y)) for x in range(w // 2 - 1, w // 2 + 2) for y in range(cy - 1, cy + 2)]
    return sum(px) / len(px) < 180


def _page_y(obj) -> float:
    x0, y0, x1, y1 = obj.get_bounds()
    c = obj.container
    while c is not None and hasattr(c, "get_matrix"):
        m = c.get_matrix()
        (x0, y0), (x1, y1) = m.on_point(x0, y0), m.on_point(x1, y1)
        c = c.container
    return (y0 + y1) / 2


def _finds(tp, needle: str):
    s = tp.search(needle)
    while True:
        hit = s.get_next()
        if not hit:
            return
        yield tp.get_charbox(hit[0])


def read_pdf(path: Path) -> tuple[list[str], list[tuple]]:
    """(page texts, events). events: (page, -y, kind, value) in document order for fund starts and ticked boxes."""
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(path))
    texts, events = [], []
    for n in range(len(doc)):
        page = doc[n]
        tp = page.get_textpage()
        text = tp.get_text_bounded()
        texts.append(text)
        if not any(k in text for k in (FUND_MARK, "master fund", "feeder fund", "securitized asset fund")):
            continue
        imgs = list(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]))
        height = page.get_height()                # text and image positions are both page coordinates
        boxes = sorted(((_page_y(i), i.get_bounds()[0], i) for i in imgs), key=lambda b: b[1])

        def rows(needle):
            for box in _finds(tp, needle):
                y = (box[1] + box[3]) / 2
                if -5 <= y <= height + 5:
                    yield y, [b for b in boxes if abs(b[0] - y) < 11]
        # a heading that straddles a page break is found on both pages: keep as many as this page's own text holds
        marks = sorted((y for y, _ in rows(FUND_MARK)), key=lambda y: -min(y, height - y))[:text.count(FUND_MARK)]
        for y in marks:
            events.append((n, -y, "fund", None))
        for needle, kind in (('Is this a "master fund" in', "master_fund"), ('Is this a "feeder fund" in', "feeder_fund")):
            for y, row in rows(needle):
                if len(row) >= 2:
                    yes, no = _checked(row[0][2]), _checked(row[1][2])
                    events.append((n, -y, kind, None if yes == no else yes))
        for y, row in rows("securitized asset fund"):
            if len(row) == len(TYPES):
                on = [TYPES[i] for i, b in enumerate(row) if _checked(b[2])]
                events.append((n, -y, "fund_type", on[0] if on else None))
        page.close()
    events.sort(key=lambda e: (e[0], e[1]))
    doc.close()
    return texts, events


def _one(pat: str, block: str) -> str | None:
    m = re.search(pat, block, re.S)
    return m.group(1).strip() if m else None


def _num(v: str | None) -> float | None:
    return float(v.replace(",", "")) if v and v.replace(",", "").isdigit() else None


def parse(texts: list[str], events: list[tuple]) -> list[dict]:
    """One dict per Schedule D 7.B.(1) private fund. Raises when a fund block can't be read."""
    full = "\n".join(texts).replace("\r", "")
    blocks = full.split(FUND_MARK)[1:]
    boxes: list[dict] = []
    for _, _, kind, value in events:
        if kind == "fund":
            boxes.append({})
        elif boxes and kind not in boxes[-1]:
            boxes[-1][kind] = value
    if len(boxes) != len(blocks):
        raise ValueError(f"checkbox pass found {len(boxes)} funds, text pass {len(blocks)}")
    out = []
    for block, ticks in zip(blocks, boxes):
        name = _one(r"\(a\)\s*Name of the private fund:\s*\n(.*?)\n\s*\(b\)\s*Private fund identification number", block)
        fund_id = _one(r"Private fund identification number:.*?(805-\d{6,12})", block)
        gav = _num(_one(r"Current gross asset value of the private fund:[^$]{0,80}\$\s*([\d,]+)", block))
        owners = _num(_one(r"number of the private fund's beneficial\s+owners:(?:[^\d\n]{0,40}\n)+\s*([\d,]+)", block))
        minimum = _num(_one(r"Minimum investment commitment required of an investor in the private fund:[^$]{0,80}\$\s*([\d,]+)", block))
        place = _one(r"organized:\s*\n(.*?)\n\s*3\.", block) or ""
        state = _one(r"State:[ \t]*([^\n]*?)[ \t]*Country:", place)
        country = _one(r"Country:[ \t]*\n?([^\n]+)", place)
        if not (name and fund_id and gav is not None):
            raise ValueError(f"unreadable fund block: name={name!r} id={fund_id!r} gav={gav!r}")
        out.append({"fund_id": fund_id, "fund_name": " ".join(name.split()), "state": state or None, "country": country,
                    "fund_type": ticks.get("fund_type"), "gav": gav, "min_investment": minimum,
                    "owners": int(owners) if owners is not None and owners < 2e9 else None,
                    "master_fund": ticks.get("master_fund"), "feeder_fund": ticks.get("feeder_fund")})
    return out


# --- refresh -------------------------------------------------------------------------------------------------
def _save(conn, crd, latest, loaded, status, funds=None, error=None):
    conn.execute("""INSERT INTO adv_current_advisers (crd, latest_filed, loaded_filed, checked, funds, status, error)
                    VALUES (%s,%s,%s,now(),%s,%s,%s) ON CONFLICT (crd) DO UPDATE SET latest_filed = excluded.latest_filed,
                    loaded_filed = excluded.loaded_filed, checked = now(), funds = excluded.funds,
                    status = excluded.status, error = excluded.error""", (crd, latest, loaded, funds, status, error))


def refresh(crd: str, max_age_hours: float = 20, status=log.info) -> str:
    """Check IAPD for a newer filing and load it. Returns ok | bulk | gone | error."""
    with db.connect() as conn:
        row = conn.execute("""SELECT status, loaded_filed, checked > now() - make_interval(secs => %s)
                              FROM adv_current_advisers WHERE crd = %s""", (max_age_hours * 3600, crd)).fetchone()
        if row and row[2] and row[0] != "error":
            return row[0]
        bulk = conn.execute("""SELECT max(x.submitted) FROM adv_filings x WHERE x.crd = %s
                               AND EXISTS (SELECT 1 FROM adv_funds f WHERE f.filing_id = x.filing_id)""", (crd,)).fetchone()[0]
    latest = None
    try:
        latest = latest_filed(crd)
        with db.connect() as conn:
            if latest is None:
                _save(conn, crd, None, None, "gone")
                return "gone"
            if bulk and latest <= bulk:
                _save(conn, crd, latest, bulk, "bulk")
                return "bulk"
            if row and row[0] == "ok" and row[1] == latest:
                conn.execute("UPDATE adv_current_advisers SET checked = now(), latest_filed = %s WHERE crd = %s", (latest, crd))
                return "ok"
        texts, events = read_pdf(download_pdf(crd, status))
        filed = cover_date(texts[0])              # the date cited is the Form ADV's own, never a download date
        if filed > latest and re.search(r"\bFinal\b", texts[0]):     # the adviser's last filing: it reports nothing now
            with db.connect() as conn:
                conn.execute("DELETE FROM adv_current_funds WHERE crd = %s", (crd,))
                _save(conn, crd, latest, filed, "gone", error=f"final Form ADV filed {filed}")
            return "gone"
        if filed != latest:
            raise ValueError(f"filing is dated {filed} but IAPD lists {latest}")
        funds = parse(texts, events)
        unique = {f["fund_id"]: f for f in funds}
        with db.connect() as conn:
            conn.execute("DELETE FROM adv_current_funds WHERE crd = %s", (crd,))
            cols = ("fund_id", "fund_name", "state", "country", "fund_type", "gav", "min_investment", "owners",
                    "master_fund", "feeder_fund")
            with conn.cursor() as cur, cur.copy(f"COPY adv_current_funds (crd, filed, {', '.join(cols)}) FROM STDIN") as cp:
                for f in unique.values():
                    cp.write_row([crd, latest] + [f[c] for c in cols])
            _save(conn, crd, latest, latest, "ok", len(unique))
        return "ok"
    except Exception as e:  # noqa: BLE001 - one unreadable filing never stops the run; its adviser stays unverified
        with db.connect() as conn:
            _save(conn, crd, latest, None, "error", error=f"{type(e).__name__}: {e}"[:300])
        status(f"adv_current {crd}: {type(e).__name__}: {str(e)[:200]}")
        return "error"


def known(crd: str) -> dt.date | None:
    """The latest filing date IAPD showed at the last successful check."""
    with db.connect() as conn:
        r = conn.execute("""SELECT latest_filed FROM adv_current_advisers WHERE crd = %s
                            AND status IN ('ok', 'bulk')""", (crd,)).fetchone()
    return r[0] if r else None


PRIORITY = """
WITH f AS (SELECT fund_id FROM (SELECT r->>'fund_id' AS fund_id FROM insight_runs, jsonb_array_elements(rows) r) a
           WHERE fund_id IS NOT NULL
           UNION SELECT subject_key FROM board_sec_adv_biggest_funds_now WHERE rank <= 500
           UNION SELECT subject_key FROM board_sec_adv_fastest_growing_now WHERE rank <= 500
           UNION SELECT subject_key FROM board_sec_adv_most_investors_now WHERE rank <= 500
           UNION SELECT subject_key FROM board_sec_adv_highest_minimum_now WHERE rank <= 500
           UNION SELECT subject_key FROM board_sec_adv_pension_backed_now WHERE rank <= 500
           UNION SELECT subject_key FROM board_sec_adv_shrinking_now WHERE rank <= 500),
c AS (SELECT a.crd FROM adv_funds a JOIN f USING (fund_id)
      UNION SELECT r->>'crd' FROM insight_runs, jsonb_array_elements(rows) r
      UNION (SELECT subject_key FROM board_sec_adv_top_advisers_now ORDER BY value DESC LIMIT 500))
SELECT DISTINCT crd FROM c WHERE crd ~ '^[0-9]+$'
"""


def crds(which: str) -> list[str]:
    with db.connect() as conn:
        if which == "priority":
            return [r[0] for r in conn.execute(PRIORITY).fetchall()]
        return [r[0] for r in conn.execute("""
            WITH c AS (SELECT crd, max(gav) AS size FROM adv_funds WHERE crd IS NOT NULL GROUP BY crd
                       UNION ALL
                       SELECT crd, private_fund_assets FROM adv_filings WHERE source_date IS NOT NULL AND private_funds > 0)
            SELECT crd FROM c WHERE crd ~ '^[0-9]+$' GROUP BY crd ORDER BY max(size) DESC NULLS LAST""").fetchall()]


def run(ids: list[str], status=print) -> dict:
    setup()
    seen: dict[str, int] = {}
    for i, crd in enumerate(ids, 1):
        r = refresh(crd, status=status)
        seen[r] = seen.get(r, 0) + 1
        if i % 50 == 0 or i == len(ids):
            status(f"adv_current: {i}/{len(ids)} {seen}")
            refresh_views() if i % 500 == 0 or i == len(ids) else None
    return seen


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "priority"
    say = lambda m: print(f"{dt.datetime.now():%H:%M:%S} {m}", flush=True)  # noqa: E731
    if cmd == "views":
        setup()
        refresh_views()
    elif cmd == "crd":
        run(sys.argv[2:], say)
        refresh_views()
    else:
        run(crds(cmd), say)
