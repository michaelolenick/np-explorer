"""Datasets not checked per entity: is the release we loaded still the publisher's newest? (owner, 2026-12-22)

cols: {"sources": [names]} -- every named source must pass, or every row is held. Each name has one checker in
CHECKERS that asks the publisher now (HEAD on the file we loaded, the publisher's "last updated" field, or its listing
page). Holds: the publisher has something newer, the answer can't be read, what we loaded isn't recorded, or the name
is unknown. Sources with no possible check are listed in NO_CHECK with the reason, and are always held. "We loaded it
recently" is never a check. Answers are kept for TTL seconds, so one run asks each publisher once.

FSIS: this module never calls FSIS (the agreement is one request a night, from prod). The nightly request's recorded
result is the check, and only while it is under 24 hours old.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import subprocess
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

from app import db
from loader import fetch, rawarchive

log = logging.getLogger("np.freshness.release")

TTL = 3600
FSIS_RAW = Path("/data/raw/fsis/latest.json")
FSIS_MAX_AGE = dt.timedelta(hours=24)

_cache: dict[str, tuple[float, str | None]] = {}


class Stale(Exception):
    """The publisher has something newer than we loaded."""


class CannotCheck(Exception):
    pass


def clear() -> None:
    _cache.clear()


# ---------------------------------------------------------------- the three doors to the outside (tests replace them)
def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _query(sql: str, params=()) -> list[dict]:
    with db.conn(timeout="120s") as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _archive(source: str) -> list[dict]:
    """The raw archive's rows for a source, newest first."""
    return rawarchive.index().find(source=source)


def _request(method: str, url: str, *, params=None, headers=None) -> tuple[int, dict, str]:
    """(status, lower-cased headers, body; no body for HEAD). One polite try through loader.fetch; curl for the hosts
    that refuse python clients."""
    host = url.split("/")[2].lower()
    if fetch.host_cfg(host).get("curl"):
        cmd = ["curl", "-sSL", "-A", fetch.user_agent(), "--max-time", "60", "-D", "-"]
        cmd += ["-I"] if method == "HEAD" else []
        with fetch._HostLock(host, timeout=30) as lk:
            lk.pace(fetch.host_cfg(host).get("interval", fetch.DEFAULT_INTERVAL))
            out = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=90)
        blocks = re.split(r"\r?\n\r?\n", out.stdout)
        heads = [b for b in blocks if b.startswith("HTTP/")]
        if out.returncode or not heads:
            raise CannotCheck(f"{host}: curl failed")
        lines = heads[-1].splitlines()
        h = {k.strip().lower(): v.strip() for k, v in (x.split(":", 1) for x in lines[1:] if ":" in x)}
        return int(lines[0].split()[1]), h, "" if method == "HEAD" else blocks[-1]
    r = fetch._do(method, url, params=params, headers={"Accept-Encoding": "identity", **(headers or {})}, timeout=90,
                  interactive=True, allow_redirects=True)
    return r.status_code, {k.lower(): v for k, v in r.headers.items()}, "" if method == "HEAD" else r.text


def _text(url: str, **kw) -> str:
    status, _h, body = _request("GET", url, **kw)
    if status != 200:
        raise CannotCheck(f"{url.split('/')[2]} answered HTTP {status}")
    return body


def _json(url: str, **kw):
    return json.loads(_text(url, **kw))


def _head(url: str) -> dict:
    status, h, _b = _request("HEAD", url)
    if status != 200:
        raise CannotCheck(f"{url.split('/')[2]} answered HTTP {status}")
    return h


# ---------------------------------------------------------------- comparisons
def _etag(v) -> str:
    return re.sub(r"-gzip$", "", (v or "").removeprefix("W/").strip().strip('"'))


def _http_date(v) -> dt.datetime:
    try:
        d = parsedate_to_datetime(v)
    except (TypeError, ValueError):
        raise CannotCheck(f"unreadable date {v!r}") from None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _same_file(url: str, *, etag=None, last_modified=None, size=None) -> None:
    """The publisher's file is still the one with these marks. No etag or Last-Modified to compare: can't check."""
    h = _head(url)
    name = url.split("?")[0].rsplit("/", 1)[-1]
    live_etag, live_lm, live_size = _etag(h.get("etag")), h.get("last-modified"), h.get("content-length")
    if live_etag and _etag(etag) and live_etag == _etag(etag):
        return
    if live_lm and last_modified:
        if live_lm == last_modified and (not size or not live_size or int(live_size) == int(size)):
            return
    elif not (live_etag and _etag(etag)):
        raise CannotCheck(f"{name}: the publisher gives nothing to compare with our copy")
    raise Stale(f"the publisher's {name} changed since our copy (now dated {live_lm or 'unknown'})")


def _newest_by_url(source: str, keep) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in _archive(source):
        u = r.get("url")
        if u and u.startswith("http") and keep(u):
            out.setdefault(u, r)
    return out


def _archived_files(source: str, loaded: dt.datetime | None, keep=lambda u: True, urls=None) -> None:
    """Every file of the source is still the publisher's, and was downloaded before the last load."""
    have = _newest_by_url(source, keep)
    missing = [u for u in (urls or []) if u not in have]
    if missing or not have:
        raise CannotCheck(f"no record of downloading {missing[0] if missing else source}")
    if not loaded:
        raise CannotCheck(f"{source}: no record of when it was loaded")
    for url, r in have.items():
        if urls is not None and url not in urls:
            continue
        if r["fetched_at"] > loaded:
            raise Stale(f"a newer {source} file was downloaded than the one loaded")
        _same_file(url, etag=r.get("etag"), last_modified=r.get("last_modified"), size=r.get("size"))


def _loads(table: str) -> dict[str, dict]:
    out = {r["name"]: r for r in _query(f"SELECT * FROM {table}")}
    if not out:
        raise CannotCheck(f"{table} records nothing loaded")
    return out


def _stamp(table: str, name: str) -> str:
    v = (_loads(table).get(name) or {}).get("source_date")
    if not v:
        raise CannotCheck(f"which release is loaded was not recorded ({table} {name})")
    return v


def _keyed(stamp: str) -> dict[str, str]:
    """'3:Thu, ..|4:Thu, ..' -> {'3': .., '4': ..}."""
    return dict(p.split(":", 1) for p in stamp.split("|") if ":" in p)


def _max(sql: str, params=()):
    r = _query(sql, params)
    return r[0]["d"] if r else None


# ---------------------------------------------------------------- one checker per source
def fda_food() -> None:
    loaded = _max("SELECT max(loaded) AS d FROM food_recalls WHERE source = 'fda'")
    listing = _json("https://api.fda.gov/download.json")
    urls = [p["file"] for p in listing["results"]["food"]["enforcement"]["partitions"]]
    if not urls:
        raise CannotCheck("openFDA lists no food enforcement file")
    _archived_files("recalls_fda", loaded, urls=urls)


def fsis() -> None:
    try:
        at = dt.datetime.fromtimestamp(FSIS_RAW.stat().st_mtime, dt.timezone.utc)
        data = json.loads(FSIS_RAW.read_text())
    except (OSError, ValueError):
        data, at = None, None
    if at is None:      # not on this host: the archived response of the nightly request
        rows = [r for r in _archive("fsis") if r.get("kind") == "response"]
        if not rows or _now() - rows[0]["fetched_at"] > FSIS_MAX_AGE:
            raise CannotCheck("no FSIS nightly request recorded in the last 24 hours")
        at = rows[0]["fetched_at"]
    if _now() - at > FSIS_MAX_AGE:
        raise CannotCheck(f"the last recorded FSIS nightly request was {at:%Y-%m-%d %H:%M} UTC, over 24 hours ago")
    have = _max("SELECT max(report_date) AS d FROM food_recalls WHERE source = 'fsis'")
    if not have:
        raise CannotCheck("no FSIS recalls loaded")
    if data is not None:
        newest = max((str(r.get("field_last_modified_date") or "")[:10] for r in data
                      if r.get("langcode") == "English" and r.get("field_recall_number")), default="")
        if newest > have.isoformat():
            raise Stale(f"FSIS's nightly answer has a recall dated {newest}; loaded through {have}")
    else:               # without the answer itself we can't tell it was loaded
        if (_max("SELECT max(loaded) AS d FROM food_recalls WHERE source = 'fsis'") or at - FSIS_MAX_AGE) < at - dt.timedelta(minutes=30):
            raise CannotCheck("FSIS's nightly answer is not on this host, so it can't be compared with what is loaded")


def lobbying() -> None:
    last = _max("SELECT max(dt_posted) AS d FROM lda_filings")
    if not last:
        raise CannotCheck("no lobbying filings loaded")
    key = os.environ.get("LDA_API_KEY")
    d = _json("https://lda.gov/api/v1/filings/", params={"filing_dt_posted_after": (last + dt.timedelta(seconds=1)).isoformat(),
                                                        "page_size": 1},
              headers={"Authorization": f"Token {key}"} if key else None)
    if d["count"]:
        raise Stale(f"LDA lists {d['count']:,} filings posted after our newest ({last:%Y-%m-%d})")


def usaspending() -> None:
    have: dict[tuple[int, str], str] = {}
    for r in _query("SELECT fiscal_year, kind, max(file) AS file FROM usa_runs WHERE finished IS NOT NULL GROUP BY 1, 2"):
        have[(r["fiscal_year"], r["kind"])] = r["file"]
    if not have:
        raise CannotCheck("no USAspending load recorded")
    today = _now().date()
    current = today.year + (today.month >= 10)
    for fy in sorted({y for y, _ in have} | {current}, reverse=True):
        xml = _text(f"https://files.usaspending.gov/award_data_archive/?prefix=FY{fy}_All_")
        keys = re.findall(rf"<Key>(FY{fy}_All_(Assistance|Contracts)_Full_\d+\.zip)</Key>", xml)
        if not keys:
            raise CannotCheck(f"USAspending lists no archive file for FY{fy}")
        for name, word in sorted(keys, reverse=True):
            kind = "contract" if word == "Contracts" else "assistance"
            if name > have.get((fy, kind), ""):
                raise Stale(f"USAspending published {name}; loaded {have.get((fy, kind)) or 'none for that year'}")


def fec() -> None:
    runs = _query("SELECT cycle, max(started) AS d FROM fec_runs WHERE status = 'done' GROUP BY cycle ORDER BY cycle DESC")
    if not runs:
        raise CannotCheck("no FEC load recorded")
    today = _now().year
    if runs[0]["cycle"] < today + today % 2:
        raise Stale("the current FEC cycle is not loaded")
    for r in runs:
        c, yy = r["cycle"], str(r["cycle"])[2:]
        for name in ("indiv", "cm"):
            posted = _http_date(_head(f"https://www.fec.gov/files/bulk-downloads/{c}/{name}{yy}.zip").get("last-modified"))
            if posted > r["d"]:
                raise Stale(f"the FEC posted a newer {name}{yy}.zip on {posted:%Y-%m-%d}")


def form5500() -> None:
    files = []
    for t in ("form5500_files", "form5500_detail_files"):
        got = _query(f"SELECT file, year, bytes, loaded FROM {t}")
        if not got:
            raise CannotCheck(f"{t} records nothing loaded")
        files += got
    base = "https://www.askebsa.dol.gov/FOIA%20Files/{}/Latest/{}"
    for f in files:
        h = _head(base.format(f["year"], f["file"]))
        lm = _http_date(h.get("last-modified"))
        if lm > f["loaded"] or (f["bytes"] and h.get("content-length") and f["file"].endswith(".zip")
                                and int(h["content-length"]) != f["bytes"]):
            raise Stale(f"DOL republished {f['file']} ({lm:%Y-%m-%d})")
    year = max(f["year"] for f in files) + 1
    status, h, _b = _request("HEAD", base.format(year, f"F_5500_{year}_Latest.zip"))
    if status == 200 and "html" not in h.get("content-type", ""):
        raise Stale(f"DOL has published plan year {year}, not loaded")
    if status not in (200, 404):
        raise CannotCheck(f"DOL answered HTTP {status} for plan year {year}")


def fda_device() -> None:
    idx = _json("https://api.fda.gov/download.json")["results"]["device"]
    loads = _loads("fdadevice.loads")
    for s in ("510k", "classification", "enforcement", "recall"):
        have = (loads.get(s) or {}).get("source_date")
        if not have:
            raise CannotCheck(f"openFDA device {s}: loaded release not recorded")
        if idx[s]["export_date"] != have:
            raise Stale(f"openFDA exported device {s} on {idx[s]['export_date']}; loaded {have}")


def nhtsa() -> None:
    base = "https://static.nhtsa.gov/odi/ffdd/"
    loaded = min((r["loaded"] for r in _loads("nhtsa.loads").values()), default=None)
    _archived_files("nhtsa", loaded, urls=[base + f + ".zip" for f in
                                           ("rcl/FLAT_RCL_POST_2010", "rcl/FLAT_RCL_PRE_2010", "inv/FLAT_INV", "cmpl/FLAT_CMPL")])


def orangebook() -> None:
    _same_file("https://www.fda.gov/media/76860/download", last_modified=_stamp("orangebook.loads", "products"))


def clinicaltrials() -> None:
    have = _stamp("ct.loads", "studies").split("|")[-1]
    live = _json("https://clinicaltrials.gov/api/v2/version")["dataTimestamp"]
    if live != have:
        raise Stale(f"ClinicalTrials.gov data is dated {live}; loaded {have}")


def cms() -> None:
    ids = {"nh_providers": "4pq5-n9py", "nh_owners": "y2hd-n93e", "nh_penalties": "g6vv-u9sr",
           "nh_deficiencies": "r5ix-sfxw", "hospitals": "xubh-q36u", "hrrp": "9n3s-kdb3"}
    loads = _loads("cms.loads")
    names = {"nh_owners": "owners", "hrrp": "hospitals"}
    for key, ds in ids.items():
        have = (loads.get(names.get(key, key)) or {}).get("source_date")
        if not have:
            raise CannotCheck(f"CMS {key}: which release is loaded was not recorded")
        live = _json(f"https://data.cms.gov/provider-data/api/1/metastore/schemas/dataset/items/{ds}").get("modified")
        if not live or live > have:
            raise Stale(f"CMS modified {key} on {live}; loaded {have}")


def fdic() -> None:
    loads = _loads("fdic.loads")
    for name in ("institutions", "locations", "failures", "financials"):
        have = (loads.get(name) or {}).get("api_index")
        if not have:
            raise CannotCheck(f"FDIC {name}: loaded index not recorded")
        live = _json(f"https://api.fdic.gov/banks/{name}", params={"limit": 1, "format": "json"})["meta"]["index"]["name"]
        if live != have:
            raise Stale(f"FDIC has a newer {name} index ({live}; loaded {have})")


def fcc_uls() -> None:
    have = _keyed(_stamp("fcc.loads", "licenses"))
    for key, lm in have.items():
        _same_file(f"https://data.fcc.gov/download/pub/uls/complete/l_{key}.zip", last_modified=lm)


def ucmr() -> None:
    page = _text("https://www.epa.gov/dwucmr/occurrence-data-unregulated-contaminant-monitoring-rule")
    links = {m.group(2): m.group(1) for m in re.finditer(r'href="([^"]*/ucmr(\d+)-occurrence-data\.zip)"', page)}
    have = _keyed(_stamp("ucmr.loads", "results"))
    newer = [n for n in links if int(n) > max(int(k) for k in have)]
    if newer:
        raise Stale(f"EPA lists UCMR {newer[0]} data, not loaded")
    for n, lm in have.items():
        if n not in links:
            raise CannotCheck(f"EPA's page no longer lists UCMR {n}")
        url = links[n] if links[n].startswith("http") else "https://www.epa.gov" + links[n]
        _same_file(url, last_modified=lm)


def sbir() -> None:
    _same_file("https://data.www.sbir.gov/mod_awarddatapublic_no_abstract/award_data_no_abstract.csv",
               last_modified=_stamp("sbir.loads", "awards"))


def sam() -> None:
    d = _json("https://sam.gov/api/prod/fileextractservices/v1/api/listfiles?domain=Entity%20Registration%2FPublic%20V2&privacy=Public")
    names = [m.group(1) for i in d["_embedded"]["customS3ObjectSummaryList"]
             if (m := re.fullmatch(r"SAM_PUBLIC_UTF-8_MONTHLY_V2_(\d{8})\.ZIP", i["displayKey"]))]
    have = _stamp("sam.loads", "entities")
    if not names:
        raise CannotCheck("SAM.gov lists no monthly extract")
    if max(names) != have:
        raise Stale(f"SAM.gov's monthly extract is {max(names)}; loaded {have}")


def fmcsa() -> None:
    have = dict(p.split(":", 1) for p in _stamp("fmcsa.loads", "carriers").split("|") if ":" in p)
    if not have:
        raise CannotCheck("FMCSA: loaded release not recorded")
    for ds, at in have.items():
        live = str(_json(f"https://data.transportation.gov/api/views/{ds}.json")["rowsUpdatedAt"])
        if live != at:
            raise Stale(f"data.transportation.gov updated {ds} after our copy")


def parcels() -> None:
    have = json.loads(_stamp("parcels.loads", "parcels"))
    if str(_json("https://data.cityofnewyork.us/api/views/64uk-42ks.json")["rowsUpdatedAt"]) != have.get("nyc"):
        raise Stale("New York City updated PLUTO after our copy")
    r = _json("https://phl.carto.com/api/v2/sql",
              params={"q": "select count(*) c, max(recording_date) m from opa_properties_public"})["rows"][0]
    if f"{r['c']}|{r['m']}" != have.get("phl"):
        raise Stale("Philadelphia's property data changed after our copy")
    year, lm = have["hcad"].split("|", 1)
    _same_file(f"https://download.hcad.org/data/CAMA/{year}/Real_acct_owner.zip", last_modified=lm)
    status, h, _b = _request("HEAD", f"https://download.hcad.org/data/CAMA/{int(year) + 1}/Real_acct_owner.zip")
    if status == 200 and "html" not in h.get("content-type", ""):
        raise Stale(f"Harris County has published {int(year) + 1}, not loaded")


def openpayments() -> None:
    loaded = _max("SELECT min(loaded) AS d FROM op_files WHERE year = (SELECT max(year) FROM op_files)")
    year = _max("SELECT max(year) AS d FROM op_files")
    if not loaded:
        raise CannotCheck("no Open Payments load recorded")
    items = _json("https://openpaymentsdata.cms.gov/api/1/metastore/schemas/dataset/items")
    detail = [(int(m.group(1)), x.get("modified") or "") for x in items
              if (m := re.fullmatch(r"(\d{4}) (?:General|Research|Ownership) Payment Data", x.get("title", "")))]
    if not detail:
        raise CannotCheck("CMS lists no Open Payments detail file")
    for y, modified in detail:
        if y > year:
            raise Stale(f"CMS has published program year {y}, not loaded")
        if not modified or modified[:10] >= loaded.date().isoformat():
            raise Stale(f"CMS republished {y} Open Payments on {modified[:10] or 'an unknown date'}")


def census_acs() -> None:
    from app.census_boards import SOURCE
    m = re.search(r"\b(20\d\d)-(20\d\d) five-year", SOURCE)
    if not m:
        raise CannotCheck("the loaded ACS years are not stated")
    nxt = int(m.group(2)) + 1
    status, _h, _b = _request("GET", f"https://api.census.gov/data/{nxt}/acs/acs5.json")
    if status == 200:
        raise Stale(f"the Census Bureau has released the {nxt - 4}-{nxt} five-year estimates")
    if status != 404:
        raise CannotCheck(f"api.census.gov answered HTTP {status}")


def fred() -> None:
    key = os.environ.get("FRED_API_KEY")
    if not key:
        raise CannotCheck("no FRED API key")
    for kind in ("unemployment_rate", "per_capita_income"):
        r = _query("""SELECT min(l.series_id) AS sid, percentile_disc(0.05) WITHIN GROUP (ORDER BY l.fetched_at) AS d
                      FROM fred.loads l JOIN fred.area_latest a ON a.series_id = l.series_id
                      WHERE a.kind = %s AND a.geo_level = 'county' AND l.status = 'ok'""", (kind,))[0]
        if not r["sid"]:
            raise CannotCheck(f"no FRED county {kind} series loaded")
        api = "https://api.stlouisfed.org/fred/"
        common = {"api_key": key, "file_type": "json"}
        rel = _json(api + "series/release", params={**common, "series_id": r["sid"]})["releases"][0]["id"]
        dates = _json(api + "release/dates", params={**common, "release_id": rel, "sort_order": "desc", "limit": 1})
        latest = dates["release_dates"][0]["date"]
        if latest >= r["d"].date().isoformat():
            raise Stale(f"FRED released new {kind.replace('_', ' ')} data on {latest}, after our copy")


def gleif() -> None:
    have = _max("SELECT value AS d FROM gleif.meta WHERE key = 'published'")
    for kind in ("lei2", "rr"):
        live = _json(f"https://goldencopy.gleif.org/api/v2/golden-copies/publishes/{kind}/latest")["data"]["publish_date"][:10]
        if not have or live > have:
            raise Stale(f"GLEIF published a golden copy on {live}; loaded {have}")


def epa_echo() -> None:
    # epa.meta keeps only the day of the load, so the whole day counts
    loaded = _max("SELECT (value::date + 1)::timestamptz AS d FROM epa.meta WHERE key = 'loaded'")
    base = "https://echo.epa.gov/files/echodownloads/"
    _archived_files("epa", loaded, urls=[base + n for n in ("frs_downloads.zip", "case_downloads.zip", "echo_exporter.zip")])


def fara() -> None:
    base = "https://efile.fara.gov/bulk/zip/"
    _archived_files("fara", _max("SELECT max(loaded) AS d FROM fara_registrants"),
                    urls=[base + f"FARA_All_{n}.csv.zip" for n in ("Registrants", "ForeignPrincipals", "ShortForms")])


def uk_charities() -> None:
    tables = _query("SELECT key, etag FROM uk.meta WHERE key LIKE 'table:%%'")
    files = _query("SELECT key FROM uk.meta WHERE key LIKE 'file:%%'")
    if not tables or not files:
        raise CannotCheck("no Charity Commission load recorded")
    loaded = {_etag(t["etag"]) for t in tables}
    base = "https://ccewuksprdoneregsadata1.blob.core.windows.net/data/txt/publicextract.{}.zip"
    live = {_etag(_head(base.format(f["key"].split(":", 1)[1])).get("etag")) for f in files}
    if loaded - live:
        raise Stale("the Charity Commission has published a newer extract than the one loaded")


def uk_companies() -> None:
    have = {r["key"]: r["name"] for r in _query("SELECT key, name FROM uk_companies.meta WHERE key IN ('table:company', 'table:psc')")}
    for key, page, pattern in (
            ("table:company", "en_output.html", r"BasicCompanyDataAsOneFile-\d{4}-\d\d-\d\d\.zip"),
            ("table:psc", "en_pscdata.html", r"persons-with-significant-control-snapshot-\d{4}-\d\d-\d\d\.zip")):
        names = re.findall(pattern, _text("https://download.companieshouse.gov.uk/" + page))
        if not names or not have.get(key):
            raise CannotCheck(f"Companies House {page}: nothing to compare")
        if max(names) != have[key]:
            raise Stale(f"Companies House lists {max(names)}; loaded {have[key]}")


CHECKERS = {f.__name__: f for f in (
    fda_food, fsis, lobbying, usaspending, fec, form5500, fda_device, nhtsa, orangebook, clinicaltrials, cms, fdic, fcc_uls,
    ucmr, sbir, sam, fmcsa, parcels, openpayments, census_acs, fred, gleif, epa_echo, fara, uk_charities, uk_companies)}

_BY_FILER = "SEC filings are checked per filer (the edgar family), not as one release"
NO_CHECK = {
    "irs990": "IRS returns are checked per organization (the irs990 family), not as one release",
    "sec_insiders": _BY_FILER, "sec_formd": _BY_FILER, "sec_adv": "Form ADV is checked per adviser (the adv family)",
    "sec_ipos": _BY_FILER, "sec_buybacks": _BY_FILER, "sec_exec_pay": _BY_FILER, "student_loans": _BY_FILER,
    "pension_commitments": "pension funds' own reports: no listing to ask",
    "patents": "the USPTO release loaded is not recorded", "trademarks": "the USPTO release loaded is not recorded",
    "usasub": "USAspending subawards change daily through an API with no release to compare",
    "payroll": "dozens of state and city payroll sites: no recorded release to compare",
    "ipeds": "the IPEDS release loaded is not recorded",
    "uk_officers": "Companies House officers are fetched company by company: no release to compare",
    "wikipedia": "the Wikipedia/Wikidata dump date loaded is not checked",
}
ALIASES = {"recalls_fda": "fda_food", "lda": "lobbying", "epa": "epa_echo", "fcculs": "fcc_uls", "fdadevice": "fda_device"}

# board group (app/*boards*.py; None: the Form 990 boards without one) -> the sources a board of that group draws on.
BOARD_SOURCES = {
    "benefit-plans": ["form5500"], "banks": ["fdic"], "care": ["cms"], "census": ["census_acs"],
    "corporate": ["sec_insiders", "sec_formd", "sec_adv", "sec_buybacks", "sec_exec_pay", "pension_commitments"],
    "devices": ["fda_device"], "fedspend": ["usaspending"], "fred": ["fred", "census_acs"], "funds": ["sec_adv"],
    "ipos": ["sec_ipos"], "ipo-terms": ["sec_ipos"], "lobbying": ["lobbying"], "nhtsa": ["nhtsa"], "orangebook": ["orangebook"],
    "parcels": ["parcels"], "patents": ["patents"], "politics": ["fec"], "recalls": ["fda_food", "fsis"],
    "sam": ["sam", "usaspending"], "sbir": ["sbir"], "spectrum": ["fcc_uls"], "student-loans": ["student_loans"],
    "trials": ["clinicaltrials"], "trucking": ["fmcsa"], "uk": ["uk_charities"], "uk-companies": ["uk_companies", "uk_officers"],
    "schools": ["payroll", "ipeds", "irs990"], "galas": ["irs990"], "beyond": ["irs990"], None: ["irs990"], "usasub": ["usasub"], "water": ["ucmr"], "wikipedia": ["wikipedia"],
}


def status(name: str) -> str | None:
    """None: the publisher was asked and has nothing newer. Otherwise why items from this source are held."""
    name = ALIASES.get(name, name)
    if name in NO_CHECK:
        return f"no freshness check is possible for {name}: {NO_CHECK[name]}"
    if name not in CHECKERS:
        return f"no freshness check exists for the source {name!r}"
    hit = _cache.get(name)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    try:
        CHECKERS[name]()
        reason = None
    except Stale as e:
        reason = f"{name}: {e}"
    except CannotCheck as e:
        reason = f"could not check {name}: {e}"
    except Exception as e:  # noqa: BLE001 - "can't check" means hold; the message may carry a URL with a key
        log.warning("release check %s failed", name, exc_info=True)
        reason = f"could not check {name} ({type(e).__name__})"
    _cache[name] = (time.time(), reason)
    return reason


def check(rows: list[dict], cols: dict) -> list[str | None]:
    names = cols.get("sources") or []
    if not names:
        return ["no source named for the freshness check"] * len(rows)
    bad = [r for r in (status(n) for n in names) if r]
    return ["; ".join(bad) or None] * len(rows)
