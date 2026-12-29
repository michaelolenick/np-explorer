"""State and city payroll (owner, 2026-11-04): public-employee pay files that governments publish for download
with employee names, for jurisdictions the university payroll (scripts/unipay/) doesn't cover. Loaded into the
same staging tables (unipay.public_payroll_sources, unipay.public_payroll_records) under source keys gov_*, so
loader/colleges.py copies them into payroll_rows and payroll_person_years with everything else; link_rows() then
matches the people to person pages (a full name with a middle name or initial, on exactly one person page, in one
of that person's states), and app/pay.py shows them at /pay.

Each source below says where its file is, what each row is, and how pay is read. Pay is as published; where a
publisher gives only an hourly rate, pay is the rate times 2,080 hours and the row says so (pay_components).
Transaction-level files (Nevada, the MTA, Philadelphia's quarters) are summed per person, employer, title and year.

Not loaded (needs a login, a CAPTCHA, per-name search or scraping; see the owner's list): Washington state (bulk
file by email request), Ohio (DataOhio account), North Carolina, Arizona, Tennessee, Wisconsin, Kentucky,
Louisiana, Utah, Arkansas (WAF), Idaho, West Virginia, New Hampshire, South Dakota, North Dakota, Mississippi,
the University of California, Texas and others that publish no names (California state, Houston, Dallas,
Virginia, Oregon, San Diego) or no file at all.

Usage: .venv/bin/python -m loader.gov_payroll [KEY ...] | all | finish
  KEY ...   fetch and stage those sources (replacing their rows)
  all       every source
  finish [KEY ...]  copy staged rows into payroll_rows, person-years, source totals and links (only rows that differ)
  update [KEY ...]   NIGHTLY: only sources (or years) whose file changed, writing only the rows that differ (exit 9: nothing new)

update asks each publisher what version it has (Socrata rowsUpdatedAt, ETag or Last-Modified; a hash where there is neither, weekly),
compares it with unipay.gov_payroll_checks (never with files on this disk), and runs finish for the sources whose rows changed.
One source failing does not stop the others (exit 1 at the end).
"""

from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import hashlib
import io
import json
import re
import sys
import tarfile
import time
import urllib.parse
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

from app.names import normalize_name
from loader import db, fetch
from loader.source import Problems, SourceDown

RAW = Path("/bulk/gov_payroll")     # downloaded files and API pages, per source key (also kept in the raw archive, source "gov_payroll")
HOURS = 2080
MA_UNIVERSITY_CODES = {"UMS", "BSC", "FSC", "FRC", "SSA", "WSC", "WOR", "MCA", "NAC", "MMA", "BCC", "BRC", "BHC", "CCC",
                       "GCC", "HCC", "MAS", "MBC", "MCC", "MWC", "NEC", "NSC", "QCC", "RCC", "STC"}   # scripts/unipay (ma)
TODAY = dt.date.today()


def _money(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace("$", "")
    if s in ("", "null", "None", "NaN"):
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _add(*vals) -> float | None:
    xs = [x for x in vals if x is not None]
    return round(sum(xs), 2) if xs else None


def _year(v) -> int | None:
    m = re.search(r"(19|20)\d\d", str(v or ""))
    return int(m[0]) if m else None


def _name(last, first, middle=None) -> str | None:
    last, first = (last or "").strip(), (first or "").strip()
    middle = (middle or "").strip()
    if not last and not first:
        return None
    given = (first + " " + middle).strip()
    return f"{last}, {given}" if last and given else (last or given)


def _s(v, n=200) -> str | None:
    v = (v or "").strip() if isinstance(v, str) else v
    return (str(v)[:n] or None) if v not in (None, "") else None


@dataclass
class Source:
    key: str
    state: str
    title: str
    publisher: str
    basis: str
    home: str                      # the publisher's page, shown as the source
    fetch: tuple                   # ("socrata", domain, id, where) | ("get", url) | ("years", [(year, url)...]) | ("post_json", url, data)
    parse: Callable                # row dict -> record dict or None (or a list of them)
    agg: str | None = None         # "sum": add pay across rows with the same agg key; "latest": keep the highest seq
    note: str = ""
    extra: dict = field(default_factory=dict)


# --- fetching ---------------------------------------------------------------------------------------------------

FRESH = False


class _Deferred(Exception):
    """A big download was put off to the quiet hours: nothing new this run for this source (its staged rows are left as they are)."""


def _file(url: str, dest: Path, status=print) -> bytes:
    """A named public file through loader.fetch (conditional, archived, paced, off-peak); the dest name is the archive key."""
    if FRESH:          # nightly update: the publisher's current file, never a copy left on this disk
        dest = dest.parent / "new" / dest.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
    r = fetch.download(url, dest, source="gov_payroll", timeout=900, status=status, force=FRESH)
    if r.deferred or r.path is None:
        raise _Deferred(url)
    return Path(r.path).read_bytes()


def _api(url: str, data: bytes | None = None, timeout: int = 900) -> bytes:
    """One request to a publisher's open-data API (documented endpoint, so robots.txt does not apply) through loader.fetch."""
    # A form post says it is one: without the header PennWATCH answers HTTP 500 (2026-12-28).
    r = fetch.post(url, data=data, headers={"Accept": "*/*", "Content-Type": "application/x-www-form-urlencoded"}, timeout=timeout, crawl=False) if data is not None \
        else fetch.get(url, headers={"Accept": "*/*"}, timeout=timeout, crawl=False)
    r.raise_for_status()
    return r.content


def _restore_tar(key: str) -> Path:
    """--from-archive: unpack the archived page bundle of one source into RAW/<key>/ ."""
    from loader import rawarchive
    d, tar = RAW / key, RAW / f"{key}.tar"
    rawarchive.restore("gov_payroll", tar, name=f"{key}.tar", date=fetch.FROM_ARCHIVE)
    d.mkdir(parents=True, exist_ok=True)
    for f in d.glob("*"):
        f.unlink()
    with tarfile.open(tar) as tf:
        tf.extractall(d, filter="data")
    tar.unlink()
    return d


def _csv_rows(data: bytes):
    text = data.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    for r in reader:
        yield {(k or "").strip(): v for k, v in r.items()}


def rows_of(src: Source, status=print):
    """Yield (row dict, file url) for every row of the source."""
    kind = src.fetch[0]
    if kind == "socrata":
        _, domain, dataset, where = src.fetch
        page, offset = 100000, 0
        if fetch.FROM_ARCHIVE:
            for f in sorted(_restore_tar(src.key).glob("*.csv")):
                for r in _csv_rows(f.read_bytes()):
                    yield r, f"https://{domain}/resource/{dataset}"
            return
        folder = RAW / src.key
        folder.mkdir(parents=True, exist_ok=True)
        for f in folder.glob("*"):
            f.unlink()
        n = 0
        while True:
            q = {"$limit": page, "$offset": offset, "$order": ":id"}
            if where:
                q["$where"] = where
            url = f"https://{domain}/resource/{dataset}.csv?" + urllib.parse.urlencode(q)
            body = _api(url)
            n += 1
            (folder / f"{n:04d}.csv").write_bytes(body)
            rows = list(_csv_rows(body))
            for r in rows:
                yield r, f"https://{domain}/resource/{dataset}"
            status(f"{src.key}: {offset + len(rows):,} rows fetched")
            if len(rows) < page:
                break
            offset += page
        fetch.archive_dir("gov_payroll", folder, name=f"{src.key}.tar", status=status)
    elif kind == "get":
        for r in _csv_rows(_file(src.fetch[1], RAW / f"{src.key}.csv", status)):
            yield r, src.fetch[1]
    elif kind == "zip_csv":
        data = _file(src.fetch[1], RAW / f"{src.key}.zip", status)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            member = next(m for m in z.namelist() if m.lower().endswith(".csv"))
            for r in _csv_rows(z.read(member)):
                yield r, src.fetch[1]
    elif kind == "years":
        for year, url in src.fetch[1]:
            try:
                data = _file(url, RAW / f"{src.key}-{year}.csv", status)
            except _Deferred:
                raise
            except Exception as e:  # noqa: BLE001
                status(f"{src.key}: {year}: {type(e).__name__}; skipped")
                continue
            n = 0
            for r in _csv_rows(data):
                r["_year"] = year
                n += 1
                yield r, url
            status(f"{src.key}: {year}: {n:,} rows")
    elif kind == "post_json":
        _, url, data = src.fetch
        if fetch.FROM_ARCHIVE:
            from loader import rawarchive
            raw = rawarchive.restore("gov_payroll", RAW / f"{src.key}.json", name=f"{src.key}.json", date=fetch.FROM_ARCHIVE).read_bytes()
        else:
            raw = _api(url, data=data.encode(), timeout=600)
            fetch.archive_bytes("gov_payroll", f"{src.key}.json", raw, url=url, status=status)
        payload = json.loads(raw)
        for r in payload["data"]:
            yield r, url
    else:
        raise ValueError(kind)


# --- parsers: a row -> {employer, name, title, department, base, other, total, year, components, key, seq} ----------

def p_nyc(r):
    ag = r.get("agency_name") or ""
    if ag.startswith("COMMUNITY COLLEGE") or ag == "GUTTMAN COMMUNITY COLLEGE":
        return None                         # loaded already as the CUNY community colleges (scripts/unipay nyc)
    ot, oth, reg = _money(r.get("total_ot_paid")), _money(r.get("total_other_pay")), _money(r.get("regular_gross_paid"))
    return {"employer": ag, "name": _name(r.get("last_name"), r.get("first_name"), r.get("mid_init")),
            "title": r.get("title_description"), "department": r.get("work_location_borough"),
            "base": _money(r.get("base_salary")) if (r.get("pay_basis") or "").startswith("per Annum") else None,
            "other": _add(ot, oth), "total": _add(reg, ot, oth), "year": _year(r.get("fiscal_year")),
            "components": {"regular_gross": reg, "overtime": ot, "other": oth, "pay_basis": r.get("pay_basis"),
                           "leave_status": r.get("leave_status_as_of_june_30")}}


def p_nj(r):
    if r.get("record_type") != "MASTER":
        return None
    y = _year(r.get("calendar_year"))
    return {"employer": r.get("master_department_agency_desc"), "name": r.get("full_name") or _name(r.get("last_name"), r.get("first_name"), r.get("middle_initial")),
            "title": r.get("master_title_desc"), "department": r.get("master_section_desc"),
            "base": _money(r.get("master_ytd_regular_pay")),
            "other": _add(_money(r.get("master_ytd_overtime_payments")), _money(r.get("master_ytd_all_other_payments"))),
            "total": _money(r.get("master_ytd_earnings")), "year": y,
            "components": {"overtime": _money(r.get("master_ytd_overtime_payments")), "other": _money(r.get("master_ytd_all_other_payments")),
                           "quarter": r.get("calendar_quarter"), "as_of": (r.get("as_of_date") or "")[:10]},
            "key": (y, r.get("payroll_id")), "seq": int(r.get("calendar_quarter") or 0)}


def p_ma(r):
    if (r.get("department_code") or "") in MA_UNIVERSITY_CODES:
        return None                         # loaded already as the university payroll (scripts/unipay ma)
    return {"employer": r.get("department_division"), "name": _name(r.get("name_last"), r.get("name_first")),
            "title": r.get("position_title"), "department": r.get("position_type"),
            "base": _money(r.get("pay_base_actual")),
            "other": _add(_money(r.get("pay_overtime_actual")), _money(r.get("pay_other_actual")), _money(r.get("pay_buyout_actual"))),
            "total": _money(r.get("pay_total_actual")), "year": _year(r.get("year")),
            "components": {"overtime": _money(r.get("pay_overtime_actual")), "other": _money(r.get("pay_other_actual")),
                           "buyout": _money(r.get("pay_buyout_actual")), "annual_rate": _money(r.get("annual_rate"))}}


def p_il(r):
    return {"employer": r.get("agency"), "name": r.get("employee_name"), "title": r.get("position_title"),
            "department": r.get("agency_division"), "base": None, "other": None, "total": _money(r.get("ytd_gross")),
            "year": _year(r.get("year")), "components": {"period_pay_rate": _money(r.get("period_pay_rate"))}}


def p_mo(r):
    return {"employer": r.get("agency_name"), "name": r.get("employee_name"), "title": r.get("position_title"),
            "department": None, "base": None, "other": None, "total": _money(r.get("ytd_gross_pay")),
            "year": _year(r.get("calendar_year")) or r.get("_year"), "components": {}}


def p_chicago(r):
    hourly = (r.get("salary_or_hourly") or "").upper() == "HOURLY"
    if hourly:
        rate, hrs = _money(r.get("hourly_rate")), _money(r.get("typical_hours")) or 40
        base = round(rate * hrs * 52, 2) if rate else None
        comp = {"annualized_from_hourly": rate, "typical_hours": hrs, "snapshot": TODAY.isoformat()}
    else:
        base, comp = _money(r.get("annual_salary")), {"snapshot": TODAY.isoformat()}
    return {"employer": r.get("department"), "name": r.get("name"), "title": r.get("job_titles"),
            "department": "Part time" if (r.get("full_or_part_time") or "") == "P" else None, "base": base, "other": None,
            "total": base, "year": TODAY.year, "components": comp}


def p_sf(r):
    if (r.get("year_type") or "") != "Fiscal":
        return None
    name = (r.get("employee_identifier") or "").strip()
    if not name or name.isdigit():
        return None                         # 2013-2016 rows carry an id, not a name
    return {"employer": r.get("department"), "name": name, "title": r.get("job"), "department": r.get("organization_group"),
            "base": _money(r.get("salaries")), "other": _add(_money(r.get("overtime")), _money(r.get("other_salaries"))),
            "total": _money(r.get("total_salary")), "year": _year(r.get("year")),
            "components": {"overtime": _money(r.get("overtime")), "other": _money(r.get("other_salaries")),
                           "benefits": _money(r.get("total_benefits")), "total_compensation": _money(r.get("total_compensation"))}}


def p_la(r):
    return {"employer": r.get("fms_department_title"), "name": _name(r.get("last_name"), r.get("first_name")),
            "title": r.get("job_title"), "department": r.get("employment_type"), "base": _money(r.get("regular_pay")),
            "other": _add(_money(r.get("overtime_pay")), _money(r.get("all_other_pay"))), "total": _money(r.get("total_pay")),
            "year": _year(r.get("pay_year")),
            "components": {"overtime": _money(r.get("overtime_pay")), "other": _money(r.get("all_other_pay")),
                           "benefits": _money(r.get("benefit_pay")), "job_status": r.get("job_status")}}


def p_nyauth(r):
    return {"employer": r.get("authority_name"), "name": _name(r.get("last_name"), r.get("first_name"), r.get("middle_initial")),
            "title": r.get("title"), "department": r.get("department") or r.get("group"),
            "base": _money(r.get("base_annualized_salary")),
            "other": _add(_money(r.get("overtime_paid")), _money(r.get("performance_bonus")), _money(r.get("extra_pay")),
                          _money(r.get("other_compensation"))),
            "total": _money(r.get("total_compensation")), "year": _year(r.get("fiscal_year_end_date")),
            "components": {"actual_salary_paid": _money(r.get("actual_salary_paid")), "overtime": _money(r.get("overtime_paid")),
                           "bonus": _money(r.get("performance_bonus")), "pay_type": r.get("pay_type")}}


def p_mta(r):
    y = _year(r.get("balance_year"))
    reg, ot = _money(r.get("regular_pay")), _add(_money(r.get("overtime_pay")), _money(r.get("overtime_bonus_pay")))
    oth = _add(_money(r.get("cash_outs")), _money(r.get("retro_pay")), _money(r.get("other_pay")))
    emp = "MTA " + (r.get("working_agency") or r.get("paying_agency") or "")
    return {"employer": emp.strip(), "name": r.get("name"), "title": r.get("working_title"), "department": r.get("working_paris_category"),
            "base": reg, "other": _add(ot, oth), "total": _add(reg, ot, oth), "year": y,
            "components": {"overtime": ot, "other": oth, "periods": 1},
            "key": (y, emp, r.get("name"), r.get("working_title"))}


def p_cincy(r):
    base = _money(r.get("annual_rt"))
    return {"employer": r.get("deptname"), "name": r.get("name"), "title": r.get("jobtitle"), "department": r.get("job_family"),
            "base": base, "other": None, "total": base, "year": TODAY.year,
            "components": {"snapshot": TODAY.isoformat(), "fte": _money(r.get("fte"))}}


def p_seattle(r):
    rate = _money(r.get("hourly_rate"))
    base = round(rate * HOURS, 2) if rate else None
    return {"employer": r.get("department"), "name": _name(r.get("last_name"), r.get("first_name")), "title": r.get("job_title"),
            "department": None, "base": base, "other": None, "total": base, "year": TODAY.year,
            "components": {"annualized_from_hourly": rate, "snapshot": TODAY.isoformat()}}


def p_vt(r):
    sal, hourly = _money(r.get("salary")), (r.get("salary_type") or "").lower().startswith("hour")
    base = round(sal * HOURS, 2) if (sal and hourly) else sal
    return {"employer": r.get("department"), "name": r.get("name"), "title": r.get("job_title"), "department": r.get("reg_temp"),
            "base": base, "other": None, "total": base, "year": _year(r.get("data_as_of")) or TODAY.year,
            "components": ({"annualized_from_hourly": sal} if hourly else {}) | {"snapshot": (r.get("data_as_of") or "")[:10]}}


def p_fl(r):
    sal, rate = _money(r.get("Salary")), _money(r.get("OPS Hourly Rate"))
    base = sal if sal else (round(rate * HOURS, 2) if rate else None)
    return {"employer": r.get("Agency Name"), "name": _name(r.get("Last Name"), r.get("First Name"), r.get("Middle Name")),
            "title": r.get("Class Title"), "department": r.get("Budget Entity"), "base": base, "other": None, "total": base,
            "year": TODAY.year, "components": ({"annualized_from_hourly": rate} if rate and not sal else {})
            | {"employee_type": r.get("Employee Type"), "full_part": r.get("Full/Part Time"), "snapshot": TODAY.isoformat()}}


def p_nv(r):
    y = _year(r.get("FISCAL_YEAR"))
    emp, title = r.get("DEPARTMENT_NAME"), r.get("POSITION_TITLE")
    name = _name(r.get("EMPL_LAST_NM"), r.get("EMPL_FIRST_NM"), r.get("EMPL_MIDDLE_NM"))
    return {"employer": emp, "name": name, "title": title, "department": r.get("POSITION_TYPE"),
            "base": _money(r.get("BASE_PAY")), "other": _money(r.get("OVERTIME_PAY")), "total": _money(r.get("PAY_AMOUNT")),
            "year": y, "components": {"overtime": _money(r.get("OVERTIME_PAY")), "fringe": _money(r.get("FRINGE_AMOUNT")), "periods": 1},
            "key": (y, r.get("Hashed Employee ID") or name, emp, title)}


def p_phila(r):
    y = _year(r.get("calendar_year"))
    base = _money(r.get("base_gross_pay_qtd"))
    oth = _add(_money(r.get("overtime_gross_pay_qtd")), _money(r.get("longevity_gross_pay_qtd")),
               _money(r.get("post_separation_gross_pay_qtd")), _money(r.get("miscellaneous_gross_pay_qtd")))
    return {"employer": r.get("department_name"), "name": _name(r.get("last_name"), r.get("first_name")), "title": r.get("title"),
            "department": r.get("employee_category"), "base": base, "other": oth, "total": _add(base, oth), "year": y,
            "components": {"overtime": _money(r.get("overtime_gross_pay_qtd")), "annual_rate": _money(r.get("base_salary")), "quarters": 1},
            "key": (y, r.get("public_id") or (r.get("last_name"), r.get("first_name"), r.get("title")))}


def _col(r, *names):
    for n in names:
        for k in r:
            if k.replace(" ", "_").upper() == n:
                return r[k]
    return None


def p_boston(r):
    total = _money(_col(r, "TOTAL_GROSS", "TOTAL_EARNINGS", "TOTAL"))
    reg = _money(_col(r, "REGULAR"))
    return {"employer": _col(r, "DEPARTMENT_NAME", "DEPARTMENT"), "name": _col(r, "NAME"), "title": _col(r, "TITLE"),
            "department": None, "base": reg, "other": _add(total, -reg) if total is not None and reg is not None else None,
            "total": total, "year": r.get("_year"),
            "components": {"overtime": _money(_col(r, "OVERTIME")), "detail": _money(_col(r, "DETAIL")), "other": _money(_col(r, "OTHER"))}}


def p_baltimore(r):
    return {"employer": r.get("AgencyName"), "name": r.get("Name"), "title": r.get("JobTitle"), "department": None,
            "base": _money(r.get("AnnualSalary")), "other": None, "total": _money(r.get("GrossPay")), "year": _year(r.get("FiscalYear")),
            "components": {"annual_salary": _money(r.get("AnnualSalary"))}}


def p_dc(r):
    base = _money(r.get("COMPRATE"))
    return {"employer": "DC government, " + (r.get("DESCRSHORT") or "").strip(), "name": _name(r.get("LAST_NAME"), r.get("FIRST_NAME")),
            "title": r.get("JOBTITLE"), "department": r.get("GVT_TYPE_OF_APPT"), "base": base, "other": None, "total": base,
            "year": 2024, "components": {"snapshot": "2024-09-26", "grade": r.get("GRADE")}}


def p_nashville(r):
    return {"employer": r.get("Home Business Unit"), "name": r.get("Employee Name"), "title": r.get("Job Class"), "department": None,
            "base": _money(r.get("Regular Pay")), "other": _add(_money(r.get("Overtime Pay")), _money(r.get("Supplemental Pay")),
                                                                _money(r.get("Longevity")), _money(r.get("Bonuses")),
                                                                _money(r.get("Payouts")), _money(r.get("Other Pay"))),
            "total": _money(r.get("Total Pay")), "year": _year(r.get("Fiscal Year")),
            "components": {"overtime": _money(r.get("Overtime Pay")), "supplemental": _money(r.get("Supplemental Pay"))}}


def p_phoenix(r):
    total = _money(r.get("Compensation"))
    return {"employer": r.get("Department"), "name": r.get("Name"), "title": r.get("Job Title"), "department": None,
            "base": None, "other": None, "total": total, "year": r.get("_year"), "components": {}}


def p_louisville(r):
    return {"employer": r.get("Department"), "name": r.get("Employee_Name"), "title": r.get("jobTitle"), "department": None,
            "base": _money(r.get("Regular_Rate")), "other": _add(_money(r.get("Overtime_Rate")), _money(r.get("Incentive_Allowance")), _money(r.get("Other"))),
            "total": _money(r.get("YTD_Total")), "year": _year(r.get("CalYear")),
            "components": {"annual_rate": _money(r.get("Annual_Rate")), "overtime": _money(r.get("Overtime_Rate"))}}


def p_pa(r):
    sal, rate, ind = _money(r.get("annualSalary")), _money(r.get("hourlyDailyRate")), (r.get("hourlyDailyRateIndicator") or "").strip()
    base = sal if sal else (round(rate * (260 if ind == "D" else HOURS), 2) if rate else None)
    return {"employer": r.get("businessAreaName"), "name": _name(r.get("lastName"), r.get("firstName")), "title": r.get("jobTitle"),
            "department": r.get("workContract"), "base": base, "other": None, "total": base, "year": _year(r.get("asOfDate")) or TODAY.year,
            "components": ({"annualized_from_" + ("daily" if ind == "D" else "hourly"): rate} if rate and not sal else {})
            | {"snapshot": (r.get("asOfDate") or "")[:10]}}


def _soc(domain, dataset, where=None):
    return ("socrata", domain, dataset, where)


MO_YEARS = {2025: "przm-8aj2", 2024: "nkgr-ek2r", 2023: "d5qn-3gs9", 2022: "7m33-xh7t", 2021: "7j8x-y8ki", 2020: "53ys-svak",
            2019: "wnyf-5ce9", 2018: "g8g2-6fyn", 2017: "mesr-3mki", 2016: "qy64-qzrf", 2015: "8yf2-bu4d", 2014: "i6tz-nkqw",
            2013: "a6nm-4wbm", 2012: "32yd-5xay", 2011: "hj93-xter", 2010: "8ama-dpbv", 2009: "j82q-875v", 2008: "uccy-42en",
            2007: "gapb-jve5"}
BOSTON = "https://data.boston.gov/dataset/418983dc-7cae-42bb-88e4-d56f5adcf869/resource/"
BOSTON_YEARS = {2025: "29b3544f-752a-4cb1-a6af-a1de153d20a0/download/employee-earnings-report-2025.csv",
                2024: "579a4be3-9ca7-4183-bc95-7d67ee715b6d/download/employee_earnings_report_2024.csv",
                2022: "63ac638b-36c4-487d-9453-1d83eb5090d2/download/finalconsolidatedcy22earnings_feb2023.xlsx-sheet1.csv",
                2021: "ec5aaf93-1509-4641-9310-28e62e028457/download/employee-earnings-report-2021.csv",
                2020: "e2e2c23a-6fc7-4456-8751-5321d8aa869b/download/city-of-boston-calendar-year-2020-earnings.csv",
                2019: "3bdfe6dc-3a81-49ce-accc-22161e2f7e74/download/allemployeescy2019_feb19_20final-all.csv",
                2018: "31358fd1-849a-48e0-8285-e813f6efbdf1/download/employeeearningscy18full.csv",
                2017: "70129b87-bd4e-49bb-aa09-77644da73503/download/employee-earnings-report-2017.csv",
                2016: "8368bd3d-3633-4927-8355-2a2f9811ab4f/download/employee-earnings-report-2016.csv",
                2015: "2ff6343f-850d-46e7-98d1-aca79b619fd6/download/employee-earnings-report-2015.csv",
                2014: "941c9de4-fb91-41bb-ad5a-43a35f5dc80f/download/employee-earnings-report-2014.csv",
                2013: "fac6a421-72fb-4f85-b4ac-4aca1e32d94e/download/employee-earnings-report-2013.csv",
                2012: "d96dd8ad-9396-484a-87af-4d15e9e2ccb2/download/employee-earnings-report-2012.csv",
                2011: "a861eff8-facc-4372-9b2d-262c2887b19e/download/employee-earnings-report-2011.csv"}
PHOENIX = "https://www.phoenixopendata.com/dataset/2b41f4f8-fe6f-48d3-8097-ad44ee5bd616/resource/"
PHOENIX_YEARS = {2016: "45ba7217-c1cf-4859-a40f-2c7f3220f5ba", 2017: "31c9219c-b5e9-41eb-a356-b8007eb8b9b8",
                 2018: "c69843c0-5885-47e7-8658-5c412825d533", 2019: "eb5a7b0f-e0d3-4769-9692-aaac697780a0",
                 2020: "50b3e8be-0691-442f-a1d8-1288376a36f4", 2021: "6b520e4b-84e5-4be2-9c20-2f84787fdd62",
                 2022: "8f46f810-986a-4eac-93d2-928805b139cb", 2023: "83331410-fa04-4ae0-89f5-e40dbca9154c",
                 2024: "3c521f8a-6dce-4341-a9a1-d71e6bc31490", 2025: "4fdc59c4-581f-4a64-9b98-e36f122b8143"}

SOURCES = [
    Source("gov_nyc", "NY", "New York City payroll (all agencies)", "NYC Office of Payroll Administration (NYC Open Data)",
           "Regular gross, overtime and other pay in the city fiscal year", "https://data.cityofnewyork.us/d/k397-673e",
           _soc("data.cityofnewyork.us", "k397-673e"), p_nyc, note="CUNY community colleges are the separate nyc source"),
    Source("gov_nj", "NJ", "New Jersey state agency payroll (YourMoney)", "State of New Jersey (data.nj.gov)",
           "Year-to-date earnings in the calendar year, from the latest quarter published", "https://data.nj.gov/d/iqwc-r2w7",
           _soc("data.nj.gov", "iqwc-r2w7", "record_type='MASTER'"), p_nj, agg="latest"),
    Source("gov_ma", "MA", "Massachusetts CTHRU statewide payroll (state departments)", "Massachusetts Office of the Comptroller (CTHRU)",
           "Total pay in the calendar year", "https://cthru.data.socrata.com/d/9ttk-7vz6", _soc("cthru.data.socrata.com", "9ttk-7vz6"), p_ma,
           note="the universities are the separate ma source"),
    Source("gov_il", "IL", "Illinois state employee pay (hired since 2011)", "State of Illinois (data.illinois.gov)",
           "Year-to-date gross pay in the calendar year", "https://data.illinois.gov/d/2ke2-x724", _soc("data.illinois.gov", "2ke2-x724"), p_il),
    Source("gov_mo", "MO", "Missouri state employee pay", "Missouri Office of Administration (data.mo.gov)",
           "Year-to-date gross pay in the calendar year", "https://data.mo.gov/browse?q=state%20employee%20pay",
           ("years", [(y, f"https://data.mo.gov/resource/{d}.csv?$limit=500000") for y, d in sorted(MO_YEARS.items())]), p_mo),
    Source("gov_chicago", "IL", "City of Chicago employee salaries", "City of Chicago (Chicago Data Portal)",
           "Annual salary as of the current list; hourly staff at the hourly rate times typical hours for 52 weeks",
           "https://data.cityofchicago.org/d/xzkq-xp2w", _soc("data.cityofchicago.org", "xzkq-xp2w"), p_chicago),
    Source("gov_sf", "CA", "San Francisco employee compensation", "San Francisco Controller (DataSF)",
           "Salaries, overtime and other pay in the fiscal year (names published from 2017)", "https://data.sf.gov/d/88g8-5mnd",
           _soc("data.sf.gov", "88g8-5mnd", "year_type='Fiscal'"), p_sf),
    Source("gov_la", "CA", "Los Angeles City employee payroll", "Los Angeles City Controller (Control Panel LA)",
           "Regular, overtime and other pay in the calendar year", "https://controllerdata.lacity.org/d/g9h8-fvhu",
           _soc("controllerdata.lacity.org", "g9h8-fvhu"), p_la),
    Source("gov_nyauth", "NY", "New York State public authorities payroll", "NYS Authorities Budget Office (data.ny.gov)",
           "Total compensation in the authority's fiscal year", "https://data.ny.gov/d/unag-2p27", _soc("data.ny.gov", "unag-2p27"), p_nyauth),
    Source("gov_nylocal", "NY", "New York local public authorities payroll", "NYS Authorities Budget Office (data.ny.gov)",
           "Total compensation in the authority's fiscal year", "https://data.ny.gov/d/fx93-cifz", _soc("data.ny.gov", "fx93-cifz"), p_nyauth),
    Source("gov_mta", "NY", "MTA employee payroll", "Metropolitan Transportation Authority (data.ny.gov)",
           "Regular, overtime and other pay, pay periods summed by calendar year", "https://data.ny.gov/d/kcjb-nf3e",
           _soc("data.ny.gov", "kcjb-nf3e"), p_mta, agg="sum"),
    Source("gov_cincinnati", "OH", "City of Cincinnati employee salaries", "City of Cincinnati (CincyInsights)",
           "Annual rate as of the current list", "https://data.cincinnati-oh.gov/d/wmj4-ygbf", _soc("data.cincinnati-oh.gov", "wmj4-ygbf"), p_cincy),
    Source("gov_seattle", "WA", "City of Seattle wage data", "City of Seattle (data.seattle.gov)",
           "Hourly rate times 2,080 hours (the city publishes only the rate)", "https://data.seattle.gov/d/2khk-5ukd",
           _soc("data.seattle.gov", "2khk-5ukd"), p_seattle),
    Source("gov_vt", "VT", "Vermont state employee salaries", "Vermont Department of Human Resources (data.vermont.gov)",
           "Annual salary as of the current list; hourly staff at the rate times 2,080 hours", "https://data.vermont.gov/d/jgqy-2smf",
           _soc("data.vermont.gov", "jgqy-2smf"), p_vt),
    Source("gov_fl", "FL", "Florida state employee salaries", "Florida Department of Management Services (salaries.myflorida.com)",
           "Annual salary as of the current list; OPS staff at the hourly rate times 2,080 hours", "https://salaries.myflorida.com/",
           ("get", "https://dms-media.ccplatform.net/api/search_salaries?format=csv"), p_fl),
    Source("gov_nv", "NV", "Nevada state payroll (Open Payroll)", "Nevada State Controller (Open Payroll)",
           "Pay transactions summed per person, department and title in the fiscal year", "https://nevada.payroll.socrata.com/",
           # the publisher ignores ?year= and every answer holds all the years: ONE file (three copies tripled pay until 2026-12-27)
           ("get", "https://nevada-prod.payroll.socrata.com/api/dataset_download?year=2026"), p_nv, agg="sum"),
    Source("gov_phila", "PA", "City of Philadelphia employee earnings", "City of Philadelphia Office of Human Resources (OpenDataPhilly)",
           "Quarterly gross pay summed by calendar year", "https://opendataphilly.org/datasets/employee-earnings/",
           ("get", "https://phl.carto.com/api/v2/sql?q=SELECT+*+FROM+employee_earnings&filename=employee_earnings&format=csv&skipfields=cartodb_id,the_geom,the_geom_webmercator"),
           p_phila, agg="sum"),
    Source("gov_boston", "MA", "City of Boston employee earnings", "City of Boston (Analyze Boston)",
           "Total gross earnings in the calendar year", "https://data.boston.gov/dataset/employee-earnings-report",
           ("years", [(y, BOSTON + p) for y, p in sorted(BOSTON_YEARS.items())]), p_boston),
    Source("gov_baltimore", "MD", "City of Baltimore employee salaries", "City of Baltimore (Open Baltimore)",
           "Gross pay in the city fiscal year", "https://data.baltimorecity.gov/datasets/baltimore-city-employee-salaries",
           ("get", "https://data.baltimorecity.gov/api/download/v1/items/0bceed42ed994e65bec410bdf9c383c8/csv?layers=0"), p_baltimore),
    Source("gov_dc", "DC", "DC government employee salaries", "DC Department of Human Resources (Open Data DC)",
           "Compensation rate as of the 2024 list", "https://opendata.dc.gov/datasets/dc-government-employee-salaries",
           ("get", "https://opendata.dc.gov/api/download/v1/items/c9a03cab565b44849bcfc57e63fd3591/csv?layers=35"), p_dc,
           note="the University of the District of Columbia is the separate dc source"),
    Source("gov_nashville", "TN", "Metro Nashville employee earnings", "Metropolitan Government of Nashville (data.nashville.gov)",
           "Total pay in the fiscal year", "https://data.nashville.gov/",
           ("get", "https://data.nashville.gov/api/download/v1/items/e413edb1a0854c5ab58102b001249e24/csv?layers=0"), p_nashville),
    Source("gov_phoenix", "AZ", "City of Phoenix employee compensation", "City of Phoenix (phoenixopendata.com)",
           "Compensation in the calendar year", "https://www.phoenixopendata.com/dataset/employee-compensation",
           ("years", [(y, f"{PHOENIX}{rid}/download/employee-compensation-report-{y}.csv") for y, rid in sorted(PHOENIX_YEARS.items())]), p_phoenix),
    Source("gov_louisville", "KY", "Louisville Metro employee salaries", "Louisville Metro Government (Louisville Open Data)",
           "Year-to-date total pay in the calendar year", "https://data.louisvilleky.gov/",
           ("get", "https://hub.arcgis.com/api/v3/datasets/8bd82421c9b94c37925fb37edaa1c5e8_0/downloads/data?format=csv&spatialRefId=4326&where=1%3D1"),
           p_louisville),
    Source("gov_pa", "PA", "Pennsylvania state employee salaries (PennWATCH)", "Commonwealth of Pennsylvania (PennWATCH)",
           "Annual salary as of the current list; wage staff at the hourly rate times 2,080 hours", "https://pennwatch.pa.gov/employees",
           ("post_json", "https://pennwatch.pa.gov/service/Employee/searchall", "draw=1&start=0&length=200000&agency=&position="), p_pa),
]
BY_KEY = {s.key: s for s in SOURCES}
# What app/colleges.py's payroll copy shows for each source (title, publisher, pay basis).
SOURCE_INFO = {s.key: (s.title, s.publisher, s.basis) for s in SOURCES}

COLS = ("source_id", "state", "institution", "person_name", "name_norm", "title", "department", "base_pay", "other_pay",
        "total_pay", "pay_components", "fiscal_year", "source_url", "retrieved_at", "raw")


def records(src: Source, status=print):
    """Parsed, aggregated records of a source."""
    agg: dict = {}
    n = 0
    for row, url in rows_of(src, status):
        recs = src.parse(row)
        if not recs:
            continue
        for rec in (recs if isinstance(recs, list) else [recs]):
            if not rec or not rec.get("name") or not rec.get("employer"):
                continue
            rec["url"] = url
            n += 1
            if src.agg == "sum":
                k = rec["key"]
                if k in agg:
                    a = agg[k]
                    for f in ("base", "other", "total"):
                        a[f] = _add(a[f], rec[f])
                    for f in ("overtime", "other", "periods", "quarters"):
                        if f in a["components"] or f in rec["components"]:
                            a["components"][f] = _add(a["components"].get(f), rec["components"].get(f))
                else:
                    agg[k] = rec
            elif src.agg == "latest":
                k = rec["key"]
                if k not in agg or rec["seq"] > agg[k]["seq"]:
                    agg[k] = rec
            else:
                yield rec
    if src.agg:
        yield from agg.values()


def stage(keys: list[str], status=print) -> dict:
    out = {}
    with db.connect() as conn:
        conn.execute("SET statement_timeout = 0")
        for key in keys:
            src = BY_KEY[key]
            now = dt.datetime.now(dt.UTC)
            status(f"{key}: fetching")
            conn.execute("""DELETE FROM unipay.public_payroll_records WHERE source_id IN
                            (SELECT id FROM unipay.public_payroll_sources WHERE source_key = %s)""", (key,))
            conn.execute("DELETE FROM unipay.public_payroll_sources WHERE source_key = %s", (key,))
            sid = conn.execute("""INSERT INTO unipay.public_payroll_sources (source_key, state, institution_or_system, url,
                                  retrieved_at, notes) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                               (key, src.state, src.title, src.home, now, src.note or src.basis)).fetchone()[0]
            n = 0
            try:
                with conn.cursor() as cur, cur.copy(f"COPY unipay.public_payroll_records ({', '.join(COLS)}) FROM STDIN") as cp:
                    for rec in records(src, status):
                        name = _s(rec["name"], 200)
                        comp = {k: v for k, v in (rec.get("components") or {}).items() if v not in (None, "")}
                        cp.write_row((sid, src.state, _s(rec["employer"], 200), name, normalize_name(name) or None, _s(rec.get("title")),
                                      _s(rec.get("department")), rec.get("base"), rec.get("other"), rec.get("total"),
                                      json.dumps(comp) if comp else None, rec.get("year"), rec["url"][:500], now, None))
                        n += 1
            except _Deferred as e:
                conn.rollback()     # the delete above is undone: the staged rows stay as they were
                status(f"{key}: download deferred to the quiet hours ({e}); nothing new this run")
                continue
            conn.commit()
            out[key] = n
            status(f"{key}: {n:,} rows staged")
    return out


def finish(keys: list[str] | None = None, status=print) -> None:
    """Copy the changed sources' staged rows into the site's payroll tables, writing only the rows that differ
    (never a TRUNCATE or swap): payroll_rows (same id as the staged row), person-years, source totals and links."""
    from loader import colleges
    from loader.openpayments import same_rows  # noqa: F401  (kept for source_years)
    keys = keys or [s.key for s in SOURCES]
    with db.connect() as conn:
        conn.execute("SET statement_timeout = '30min'")
        conn.execute("SET work_mem = '256MB'")
        conn.commit()
        for key in keys:
            a, b = copy_rows_of(conn, key)
            c, d = copy_person_years(conn, key)
            source_row(conn, key)
            source_years(conn, key)
            status(f"gov payroll: {key}: rows +{a:,} -{b:,}, person-years +{c:,} -{d:,}")
        link_gov(conn, colleges.COMMON_CLUSTERS, status)
    status("gov payroll: finished")


def _batched(conn, temp: str, sql: str) -> int:
    """Run sql (with %s = batch number) over every batch of the temp table's column b, committing each."""
    n = 0
    for (b,) in conn.execute(f"SELECT DISTINCT b FROM {temp} ORDER BY 1").fetchall():
        n += conn.execute(sql, (b,)).rowcount
        conn.commit()
    conn.execute(f"DROP TABLE {temp}")
    conn.commit()
    return n


def copy_rows_of(conn, key: str) -> tuple[int, int]:
    from loader import colleges as c
    mine = """FROM unipay.public_payroll_records r JOIN unipay.public_payroll_sources s ON s.id = r.source_id AND s.source_key = %s"""
    conn.execute(f"""CREATE TEMP TABLE pr_del AS SELECT p.id, (row_number() OVER ()) / {BATCH} AS b FROM payroll_rows p
                     WHERE p.source_key = %s AND NOT EXISTS (SELECT 1 {mine} WHERE r.id = p.id)""", (key, key))
    conn.execute(f"""CREATE TEMP TABLE pr_add AS SELECT r.id, (row_number() OVER ()) / {BATCH} AS b {mine}
                     WHERE NOT EXISTS (SELECT 1 FROM payroll_rows p WHERE p.id = r.id)""", (key,))
    conn.commit()
    removed = _batched(conn, "pr_del", "DELETE FROM payroll_rows t USING pr_del d WHERE d.b = %s AND t.id = d.id")
    withheld = c.WITHHELD.replace("'", "''").replace("%", "%%")
    added = _batched(conn, "pr_add", f"""
        INSERT INTO payroll_rows ({', '.join(c.PAYROLL_COLS)})
        SELECT r.id, s.source_key, r.state, r.institution, l.unitid, r.person_name, nullif(r.name_norm, ''),
               r.person_name IS NULL OR r.person_name ~* '{withheld}', nullif(trim(r.title), ''), nullif(trim(r.department), ''),
               CASE WHEN {c.ZERO.replace('%', '%%')} THEN NULL ELSE r.base_pay END, CASE WHEN {c.ZERO} THEN NULL ELSE r.other_pay END,
               CASE WHEN {c.ZERO} THEN NULL ELSE r.total_pay END,
               CASE WHEN coalesce((r.pay_components->>'year_not_published')::boolean, false) THEN NULL ELSE r.fiscal_year END,
               r.source_url, {c.PAY_NOTE}, {c.YEAR_NOTE.replace('%', '%%')}
        FROM pr_add a JOIN unipay.public_payroll_records r ON r.id = a.id
        JOIN unipay.public_payroll_sources s ON s.id = r.source_id
        LEFT JOIN payroll_labels l ON l.state = r.state AND l.label = r.institution
        WHERE a.b = %s""")
    return added, removed


def copy_person_years(conn, key: str) -> tuple[int, int]:
    """One row per person, employer and year for this source; only rows that differ are replaced."""
    from loader import colleges as c
    cols = ", ".join(c.PPY_COLS)
    flat = f"""SELECT id, source_key, state, label, unitid, person_name, name_norm, withheld, title, department,
               base_pay, other_pay, total_pay, 1 AS n_lines, fiscal_year, source_url, pay_note, year_note FROM payroll_rows"""
    conn.execute("DROP TABLE IF EXISTS py_new")
    conn.execute("CREATE TEMP TABLE py_new AS SELECT * FROM payroll_person_years WITH NO DATA")
    if key in c.SUM_LINES:
        conn.execute(f"""INSERT INTO py_new ({cols})
            SELECT min(id), source_key, state, label, min(unitid), min(person_name), name_norm, false,
                   (array_agg(title ORDER BY total_pay DESC NULLS LAST))[1], (array_agg(department ORDER BY total_pay DESC NULLS LAST))[1],
                   sum(base_pay), sum(other_pay), sum(total_pay), count(*), fiscal_year, min(source_url), max(pay_note), max(year_note)
            FROM payroll_rows WHERE source_key = %s AND NOT withheld AND name_norm IS NOT NULL
            GROUP BY source_key, state, label, name_norm, fiscal_year""", (key,))
        conn.execute(f"INSERT INTO py_new ({cols}) {flat} WHERE source_key = %s AND (withheld OR name_norm IS NULL)", (key,))
    else:
        conn.execute(f"INSERT INTO py_new ({cols}) {flat} WHERE source_key = %s", (key,))
    conn.execute("CREATE INDEX ON py_new (id)")
    conn.execute("ANALYZE py_new")
    same = f"ROW({', '.join('n.' + x for x in c.PPY_COLS)}) IS NOT DISTINCT FROM ROW({', '.join('p.' + x for x in c.PPY_COLS)})"
    conn.execute(f"""CREATE TEMP TABLE py_del AS SELECT p.id, (row_number() OVER ()) / {BATCH} AS b FROM payroll_person_years p
                     WHERE p.source_key = %s AND NOT EXISTS (SELECT 1 FROM py_new n WHERE n.id = p.id AND {same})""", (key,))
    conn.commit()
    removed = _batched(conn, "py_del", "DELETE FROM payroll_person_years t USING py_del d WHERE d.b = %s AND t.id = d.id")
    conn.execute(f"""CREATE TEMP TABLE py_add AS SELECT n.id, (row_number() OVER ()) / {BATCH} AS b FROM py_new n
                     WHERE NOT EXISTS (SELECT 1 FROM payroll_person_years p WHERE p.id = n.id)""")
    conn.commit()
    added = _batched(conn, "py_add", f"""INSERT INTO payroll_person_years ({cols}) SELECT {', '.join('n.' + x for x in c.PPY_COLS)}
                                         FROM py_new n JOIN py_add a ON a.id = n.id AND a.b = %s""")
    conn.execute("DROP TABLE py_new")
    conn.commit()
    return added, removed


def source_row(conn, key: str) -> None:
    """This source's line in payroll_sources."""
    title, publisher, basis = SOURCE_INFO[key]
    r = conn.execute("""SELECT min(s.state), min(s.url), min(r.fiscal_year), max(r.fiscal_year), count(*), count(DISTINCT r.institution)
                        FROM unipay.public_payroll_sources s JOIN unipay.public_payroll_records r ON r.source_id = s.id
                        WHERE s.source_key = %s""", (key,)).fetchone()
    if r[4]:
        conn.execute("""INSERT INTO payroll_sources AS t (source_key, state, title, publisher, pay_basis, url, first_year, last_year,
                            n_rows, n_institutions, names_truncated) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, false)
                        ON CONFLICT (source_key) DO UPDATE SET first_year = EXCLUDED.first_year, last_year = EXCLUDED.last_year,
                            n_rows = EXCLUDED.n_rows, n_institutions = EXCLUDED.n_institutions, url = EXCLUDED.url""",
                     (key, r[0], title, publisher, basis, r[1], r[2], r[3], r[4], r[5]))
    conn.commit()


def source_years(conn, key: str) -> None:
    """payroll_source_years: rows, total and top pay per source and year (what /pay/{source} shows), for one source."""
    conn.execute("DELETE FROM payroll_source_years WHERE source_key = %s", (key,))
    conn.execute("""INSERT INTO payroll_source_years (source_key, fiscal_year, n, total, top)
                    SELECT source_key, fiscal_year, count(*), sum(total_pay), max(total_pay)
                    FROM payroll_person_years WHERE source_key = %s GROUP BY 1, 2""", (key,))
    conn.commit()


def link_gov(conn, common_at: int, status=print) -> None:
    """State and city staff links (the rows with no institution): insert new, update changed, delete gone."""
    commons = {r[0] for r in conn.execute("SELECT name_norm FROM person_clusters WHERE NOT coalesce(is_institution, false) "
                                          "GROUP BY name_norm HAVING count(*) >= %s", (common_at,))}
    rows = link_rows(conn, commons)
    if not rows:
        conn.commit()
        return
    conn.execute("DROP TABLE IF EXISTS ln_new")
    conn.execute("CREATE TEMP TABLE ln_new AS SELECT * FROM payroll_person_links WITH NO DATA")
    with conn.cursor() as cur:
        db.copy_rows(cur, "ln_new", ["state", "label", "name_norm", "unitid", "cluster_id", "match", "evidence"], rows)
    held = conn.execute("SELECT count(*) FROM payroll_person_links WHERE unitid IS NULL").fetchone()[0]
    if len(rows) < 0.8 * held:
        raise RuntimeError(f"links: {len(rows):,} found, {held:,} held; nothing changed")
    key = "n.state = p.state AND n.label = p.label AND n.name_norm = p.name_norm"
    d = conn.execute(f"DELETE FROM payroll_person_links p WHERE unitid IS NULL AND NOT EXISTS (SELECT 1 FROM ln_new n WHERE {key})").rowcount
    a = conn.execute("""INSERT INTO payroll_person_links (state, label, name_norm, unitid, cluster_id, match, evidence)
                        SELECT state, label, name_norm, unitid, cluster_id, match, evidence FROM ln_new ON CONFLICT DO NOTHING""").rowcount
    u = conn.execute(f"""UPDATE payroll_person_links p SET cluster_id = n.cluster_id, match = n.match, evidence = n.evidence FROM ln_new n
                         WHERE p.unitid IS NULL AND {key} AND (p.cluster_id, p.evidence::text) IS DISTINCT FROM (n.cluster_id, n.evidence::text)""").rowcount
    conn.execute("DROP TABLE ln_new")
    conn.commit()
    status(f"gov payroll links: +{a:,} -{d:,}, {u:,} updated")


def link_rows(conn, commons: set) -> list[tuple]:
    """Person-page links for payroll people with no institution (state and city staff): the same normalized full
    name with a middle name or initial, held by exactly one person page, in one of that person's states (the
    payroll state); never a common name, an initials-only name, or a name two people share at one employer.
    Returns rows for payroll_person_links (loader/colleges.py link_people appends them)."""
    rows = conn.execute("""
        WITH pp AS (
            SELECT state, label, name_norm, min(person_name) AS person_name, min(fiscal_year) AS y0, max(fiscal_year) AS y1,
                   count(DISTINCT title) AS titles, count(*) AS n, count(DISTINCT fiscal_year) AS years
            FROM payroll_person_years
            WHERE unitid IS NULL AND NOT withheld AND name_norm IS NOT NULL AND source_key LIKE 'gov\\_%'
              AND array_length(string_to_array(name_norm, ' '), 1) >= 3
            GROUP BY 1, 2, 3),
        u AS (SELECT name_norm, min(id) AS id, min(states) AS states FROM person_clusters
              WHERE NOT coalesce(is_institution, false) GROUP BY name_norm HAVING count(*) = 1)
        SELECT pp.state, pp.label, pp.name_norm, pp.person_name, pp.y0, pp.y1, u.id
        FROM pp JOIN u ON u.name_norm = pp.name_norm
        WHERE pp.state = ANY(u.states) AND pp.n <= pp.years * 2""").fetchall()
    out = []
    for st, label, nn, pname, y0, y1, cid in rows:
        t = nn.split()
        if nn in commons or len(t[0]) < 2 or len(t[-1]) < 2:
            continue
        ev = {"payroll_name": pname, "payroll_years": f"{y0}-{y1}" if y0 != y1 else str(y0), "label": label,
              "rule": "same full name with a middle name or initial, on one person page, in the payroll state"}
        out.append((st, label, nn, None, cid, "FUZZY", json.dumps(ev)))
    return out


# ---------- nightly update ----------
CHECKS = """CREATE TABLE IF NOT EXISTS unipay.gov_payroll_checks (id bigserial PRIMARY KEY, source_key text NOT NULL, part text NOT NULL DEFAULT '',
    checked_at timestamptz NOT NULL DEFAULT now(), ok boolean NOT NULL, version text, changed bigint NOT NULL DEFAULT 0, note text)"""
EVERY_DAYS = 7
BATCH = 50_000
# pay_components carries the day a current-list source was read: that stamp alone is not a change
ROW_HASH = ("md5(ROW(state, institution, person_name, name_norm, title, department, base_pay, other_pay, total_pay, "
            "pay_components - 'snapshot', fiscal_year, source_url)::text)")


def parts_of(src: Source) -> list[tuple[str, Source]]:
    """A multi-year source is checked and rewritten year by year (part = the year file's URL); others whole."""
    if src.fetch[0] != "years":
        return [("", src)]
    return [(url, dataclasses.replace(src, fetch=("years", [(y, url)]))) for y, url in src.fetch[1]]


def version_at_source(src: Source, part: str) -> tuple[str | None, float | None]:
    """(version, epoch it changed) without downloading, or (None, None) when the publisher gives no validator."""
    url = part or (src.fetch[1] if src.fetch[0] in ("get", "zip_csv") else "")
    m = re.match(r"https://(data\.mo\.gov)/resource/([\w-]+)\.csv", url)
    if src.fetch[0] == "socrata" or m:
        domain, ds = (m[1], m[2]) if m else src.fetch[1:3]
        r = fetch.get(f"https://{domain}/api/views/{ds}.json", crawl=False, timeout=120)
        r.raise_for_status()
        at = int(r.json()["rowsUpdatedAt"])
        return f"rows:{at}", at
    if not url or "payroll.socrata.com" in url:        # Nevada builds the file per request
        return None, None
    h = fetch.head(url)
    lm = h.get("last-modified")
    at = parsedate_to_datetime(lm).timestamp() if lm else None
    if at and time.time() - at < 3600:                  # stamped "now": not a real date
        return None, None
    v = h.get("etag") or lm
    return (f"http:{v}", at) if v else (None, None)


def diff_rows(conn, sid: int, part: str) -> tuple[int, int]:
    """Make the source's (or year's) staged rows equal the temp table gp_new, writing only differences. Returns (added, removed)."""
    where, args = "source_id = %s", (sid,)
    if part:
        where, args = "source_id = %s AND source_url = %s", (sid, part[:500])
    conn.execute("DROP TABLE IF EXISTS gp_old, gp_nk, gp_del, gp_add")
    conn.execute(f"""CREATE TEMP TABLE gp_old AS SELECT id, {ROW_HASH} AS h, row_number() OVER (PARTITION BY {ROW_HASH}) AS k
                     FROM unipay.public_payroll_records WHERE {where}""", args)
    conn.execute(f"CREATE TEMP TABLE gp_nk AS SELECT ctid AS row_id, {ROW_HASH} AS h, row_number() OVER (PARTITION BY {ROW_HASH}) AS k FROM gp_new")
    conn.execute("ANALYZE gp_old")
    conn.execute("ANALYZE gp_nk")
    conn.execute(f"""CREATE TEMP TABLE gp_del AS SELECT id, (row_number() OVER ()) / {BATCH} AS b FROM gp_old o
                     WHERE NOT EXISTS (SELECT 1 FROM gp_nk n WHERE n.h = o.h AND n.k = o.k)""")
    conn.execute(f"""CREATE TEMP TABLE gp_add AS SELECT row_id, (row_number() OVER ()) / {BATCH} AS b FROM gp_nk n
                     WHERE NOT EXISTS (SELECT 1 FROM gp_old o WHERE o.h = n.h AND o.k = n.k)""")
    conn.commit()
    cols = ", ".join(COLS)
    removed = added = 0
    for (b,) in conn.execute("SELECT DISTINCT b FROM gp_del ORDER BY 1").fetchall():
        removed += conn.execute("DELETE FROM unipay.public_payroll_records t USING gp_del d WHERE d.b = %s AND t.id = d.id", (b,)).rowcount
        conn.commit()
    for (b,) in conn.execute("SELECT DISTINCT b FROM gp_add ORDER BY 1").fetchall():
        added += conn.execute(f"""INSERT INTO unipay.public_payroll_records ({cols}) SELECT {', '.join('s.' + c for c in COLS)} FROM gp_new s
                                  JOIN gp_add a ON a.row_id = s.ctid AND a.b = %s""", (b,)).rowcount
        conn.commit()
    conn.execute("DROP TABLE gp_old, gp_nk, gp_del, gp_add")
    conn.commit()
    return added, removed


def stage_new(conn, src: Source, sid: int, status=print) -> int:
    """The source's current rows into the temp table gp_new."""
    now = dt.datetime.now(dt.UTC)
    rows = []
    conn.execute("DROP TABLE IF EXISTS gp_new")
    conn.execute(f"CREATE TEMP TABLE gp_new AS SELECT {', '.join(COLS)} FROM unipay.public_payroll_records WITH NO DATA")
    conn.commit()
    for rec in records(src, status):       # fetched outside any transaction
        name = _s(rec["name"], 200)
        comp = {k: v for k, v in (rec.get("components") or {}).items() if v not in (None, "")}
        rows.append((sid, src.state, _s(rec["employer"], 200), name, normalize_name(name) or None, _s(rec.get("title")),
                     _s(rec.get("department")), rec.get("base"), rec.get("other"), rec.get("total"),
                     json.dumps(comp) if comp else None, rec.get("year"), rec["url"][:500], now, None))
        if len(rows) >= BATCH:
            with conn.cursor() as cur:
                db.copy_rows(cur, "gp_new", list(COLS), rows)
            conn.commit()
            rows = []
    with conn.cursor() as cur:
        db.copy_rows(cur, "gp_new", list(COLS), rows)
    n = conn.execute("SELECT count(*) FROM gp_new").fetchone()[0]
    conn.commit()
    return n


def content_hash(conn) -> str:
    h = conn.execute(f"SELECT md5(coalesce(string_agg(h, '' ORDER BY h), '')) FROM (SELECT {ROW_HASH} AS h FROM gp_new) x").fetchone()[0]
    conn.commit()
    return f"rows-md5:{h}"


def update_part(conn, src: Source, part: str, one: Source, status=print) -> int:
    row = conn.execute("SELECT id, retrieved_at FROM unipay.public_payroll_sources WHERE source_key = %s", (src.key,)).fetchone()
    last = conn.execute("""SELECT version FROM unipay.gov_payroll_checks WHERE source_key = %s AND part = %s AND ok AND version IS NOT NULL
                           ORDER BY id DESC LIMIT 1""", (src.key, part)).fetchone()
    recent = conn.execute("""SELECT 1 FROM unipay.gov_payroll_checks WHERE source_key = %s AND part = %s AND ok
                             AND checked_at > now() - make_interval(days => %s)""", (src.key, part, EVERY_DAYS)).fetchone()
    conn.commit()
    last = last[0] if last else None
    version, at = version_at_source(src, part)

    def mark(changed, v, note=None):
        conn.execute("INSERT INTO unipay.gov_payroll_checks (source_key, part, ok, version, changed, note) VALUES (%s,%s,true,%s,%s,%s)",
                     (src.key, part, v, changed, note))
        conn.commit()
    if version:
        if version == last:
            mark(0, version)
            return 0
        if last and last.startswith("rows:") and int(version[5:]) < int(last[5:]):
            raise RuntimeError("the publisher's data is older than what is loaded")
        if not last and row and at and at < row[1].timestamp():
            mark(0, version, "loaded after the publisher's last change")
            return 0
    elif recent:                      # only a download can tell: weekly
        return 0
    if not row:
        row = conn.execute("""INSERT INTO unipay.public_payroll_sources (source_key, state, institution_or_system, url, retrieved_at, notes)
                              VALUES (%s, %s, %s, %s, now(), %s) RETURNING id, retrieved_at""", (src.key, src.state, src.title, src.home, src.note or src.basis)).fetchone()
        conn.commit()
    sid = row[0]
    n = stage_new(conn, one, sid, status)
    held = conn.execute("SELECT count(*) FROM unipay.public_payroll_records WHERE source_id = %s AND (%s = '' OR source_url = %s)",
                        (sid, part, part[:500])).fetchone()[0]
    conn.commit()
    if not n or n < 0.8 * held:
        raise SourceDown(f"the new file has {n:,} rows, {held:,} are loaded; nothing changed")
    if not version:
        version = content_hash(conn)
        if version == last:
            mark(0, version)
            return 0
    added, removed = diff_rows(conn, sid, part)
    if added or removed:
        conn.execute("UPDATE unipay.public_payroll_sources SET retrieved_at = now() WHERE id = %s", (sid,))
    mark(added + removed, version, f"{n} rows read, {added} added, {removed} removed")
    status(f"{src.key}: {n:,} rows read, {added:,} added, {removed:,} removed")
    return added + removed


def update(keys: list[str] | None = None, status=print) -> int:
    """Exit code: 0 rows changed, 9 nothing new, 75 a source is down, 1 something failed (the others still ran)."""
    global FRESH
    FRESH = True
    lock = db.only_one("gov_payroll")
    if lock is None:
        status("gov_payroll: an update is already running")
        return 3
    conn = db.connect()
    conn.execute("SET lock_timeout = '10s'")
    conn.execute(CHECKS)
    conn.commit()
    conn.execute("SET lock_timeout = 0")
    conn.execute("SET statement_timeout = '30min'")
    conn.commit()
    changed, bad = 0, Problems("gov payroll", status)
    for src in SOURCES:
        if keys and src.key not in keys:
            continue
        for part, one in parts_of(src):
            try:
                changed += update_part(conn, src, part, one, status)
            except _Deferred:
                conn.rollback()
                status(f"{src.key}: download deferred to the quiet hours")
            except Exception as e:  # noqa: BLE001 - one publisher down (503) must not stop the rest
                conn.rollback()
                bad.add(src.key, e)
    # copy the changed sources into the site's tables (also any left over from a run that stopped)
    done = conn.execute("SELECT coalesce(max(id), 0) FROM unipay.gov_payroll_checks WHERE source_key = '_finish' AND ok").fetchone()[0]
    pending = [r[0] for r in conn.execute("""SELECT DISTINCT source_key FROM unipay.gov_payroll_checks
                   WHERE source_key <> '_finish' AND changed > 0 AND id > %s ORDER BY 1""", (done,)).fetchall()]
    conn.commit()
    if pending:
        finish(pending, status)
        conn.execute("INSERT INTO unipay.gov_payroll_checks (source_key, ok, changed, note) VALUES ('_finish', true, %s, %s)",
                     (len(pending), " ".join(pending)))
        conn.commit()
    conn.close()
    lock.close()
    status(f"gov_payroll: {changed:,} rows changed, {len(bad.down)} sources down, {len(bad.failed)} failed")
    return bad.code(changed)


def main(argv=None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "update":
        return update(argv[1:] or None)
    if argv[0] == "finish":
        finish(argv[1:] or None)
        return 0
    keys = [s.key for s in SOURCES] if argv == ["all"] else argv
    bad = [k for k in keys if k not in BY_KEY]
    if bad:
        raise SystemExit(f"unknown source {bad}")
    stage(keys)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
