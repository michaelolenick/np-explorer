#!/usr/bin/env python3
"""Render templates/ to static HTML in public/ for nginx to serve.

Stopgap until the FastAPI app renders the same templates with Jinja2.
Usage: .venv/bin/python scripts/render_static.py
"""

import os
import shutil
import tempfile
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
PUBLIC = ROOT / "public"

import sys

sys.path.insert(0, str(ROOT))
from app import boards, colleges  # noqa: E402
from app.fmt import FILTERS, current_year  # noqa: E402
from app.config import GA_MEASUREMENT_ID, NONPROFIT_LINE, ORG_ADDRESS, SITE_URL  # noqa: E402

# Shared template context. The FastAPI app should pass the same values.
CONTEXT = {
    "boards": boards,
    "colleges": colleges,   # the Data page lists which payroll states and years are loaded
    "current_year": current_year,
    "site_url": SITE_URL,   # from .env, so the dev box renders its own address
    "github_url": "https://github.com/michaelolenick/np-explorer",
    "info_email": "info@furp.org",
    "org_address": ORG_ADDRESS,
    "nonprofit_line": NONPROFIT_LINE,   # the footer line (app/config.py)
    "corrections_email": "corrections@furp.org",
    "donate_url": __import__("app.config", fromlist=["x"]).DONATE_PAYMENT_LINK,
    "asset_version": __import__("hashlib").sha1(
        b"".join((Path(__file__).resolve().parent.parent / "static" / n).read_bytes()
                 for n in ("style.css", "site.js"))).hexdigest()[:10],
}

# Not support.html: the app always serves it.
PAGES = ["index.html", "about.html", "data.html", "privacy.html", "terms.html", "404.html", "500.html",
         "429.html", "waitroom.html", "check.html"]


def main() -> None:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=True,
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    env.filters.update(FILTERS)                   # money, price and the rest, as the app has them
    env.globals["ga_id"] = GA_MEASUREMENT_ID      # the fallback pages carry the Google tag too (prod only)
    from app import contact, db, record_count
    try:
        db.pool.open()      # the home page's record total reads the database: without an open pool it logged a PoolClosed traceback every night (STUCK check, 2026-11-28)
    except Exception:  # noqa: BLE001 - no DB: the page renders without the figure, as before
        pass
    env.globals["record_count"] = record_count.total      # the home page's record total (2026-11-13); None without a DB
    env.globals["record_short"] = record_count.short
    from app import homecounts
    env.globals["home_counts"] = homecounts.get      # the front page numbers
    from app import thewire
    env.globals["wire_stories"] = thewire.stories
    env.globals["ideas_token"] = contact.issue_token   # the daily-finds signup box (templates/_ideas_signup.html)

    # Render into a temp dir, then swap it in so nginx never serves a half-written site.
    tmp = Path(tempfile.mkdtemp(prefix=".public-", dir=ROOT))
    try:
        for name in PAGES:
            html = env.get_template(name).render(**CONTEXT)
            (tmp / name).write_text(html, encoding="utf-8")
            print(f"rendered {name}")
        tmp.chmod(0o755)
        for f in tmp.iterdir():
            f.chmod(0o644)
        old = ROOT / ".public-old"
        if PUBLIC.exists():
            PUBLIC.rename(old)
        os.rename(tmp, PUBLIC)
        shutil.rmtree(old, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    print(f"wrote {len(PAGES)} pages to {PUBLIC}")


if __name__ == "__main__":
    main()
