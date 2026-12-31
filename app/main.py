"""np-explorer web app: furp.org's public data explorer (IRS Form 990 e-filings, public payrolls and more)."""

from __future__ import annotations

import logging
import re
import psycopg.errors
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs
from contextlib import asynccontextmanager
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

import csv
import io

from app import affiliation, analytics, ask, boards, colleges, contact, db, dreamer, filing_view, funders, nearby, queries, sharecard, support
from app import cite, csvfoot  # source credit: Cite this panel, CSV footers
from app.cache import ttl_lru
from app.config import BETA, GA_MEASUREMENT_ID, CORRECTIONS_EMAIL, GITHUB_URL, INFO_EMAIL, ROOT, SITE_URL, SUPPORT_EMAIL
from app import alliance, plain_words
from app import event_spending
from app.fmt import FILTERS, current_year, money, propublica_filing
from app.names import normalize_org
from app.ratelimit import RateLimiter

log = logging.getLogger("np-explorer")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.pool.open(wait=False)
    yield
    db.pool.close()


app = FastAPI(title="np-explorer", docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json",
              lifespan=lifespan)
templates = Jinja2Templates(directory=ROOT / "templates")
# A worker keeps the templates it loaded until it restarts: during a deploy's rolling restart, old workers must not
# pick up new templates that call globals only the new code defines (2026-10-22).
templates.env.auto_reload = False
templates.env.filters.update(FILTERS)
cite.install(templates.env)
from app import homecounts as _homecounts  # noqa: E402
templates.env.globals["home_counts"] = _homecounts.get
from app import thewire as _thewire  # noqa: E402
templates.env.globals["wire_stories"] = _thewire.stories      # The Wire's newest stories on the front page (app/thewire.py)
from app.freshness.boards import NOTICE as _NOTICE, notice as _board_notice  # noqa: E402
templates.env.globals.update(board_notice=_board_notice, notice_text=_NOTICE)     # every leaderboard: data date and notice
# Five example questions under the home page's search box (each runs when clicked).
NL_EXAMPLES_HOME = ["Who runs the Workforce Incubator Foundation?", "Highest-paid hospital executives in Ohio in 2022",
                    "Charities in Austin, Texas", "Who did the Gates Foundation give money to?",
                    "Compare Roger Goodell and Jamie Dimon"]
# What the search box can search. The first entry is the default; add more here.
SEARCH_TYPES = [("ask", "Plain text"), ("name", "Name"), ("firm", "Firm"), ("daf", "DAFs"), ("boards", "Boards"),
                ("nearby", "Nearby + Similar")]
SEARCH_TYPE_KEYS = {k for k, _ in SEARCH_TYPES}

def _asset_version() -> str:
    """Changes whenever a stylesheet, script or icon changes, so browsers drop their cached copy."""
    import hashlib
    h = hashlib.sha1()
    for name in ("style.css", "site.js", "nav.js", "m.js", "favicon.svg", "favicon.ico", "apple-touch-icon.png"):
        h.update((ROOT / "static" / name).read_bytes())
    return h.hexdigest()[:10]


templates.env.globals.update(evidence_text=colleges.evidence_text, colleges=colleges)
from app import slugs as _slugs  # noqa: E402

templates.env.globals["entity_path"] = _slugs.canonical
from app.config import NONPROFIT_LINE, ORG_ADDRESS, DONATE_TAX_TEXT, DONATE_EMAIL, DONATE_PAYMENT_LINK
from app.config import COLLECTIVE_INTRO, COLLECTIVE_COUNTRIES
templates.env.globals.update(beta=BETA, support_email=SUPPORT_EMAIL, nonprofit_line=NONPROFIT_LINE, org_address=ORG_ADDRESS)   # the BETA tag and footer line (app/config.BETA)
from app import seo as _seo  # noqa: E402

templates.env.globals["seo_ld"] = _seo.ld
templates.env.globals["turnstile_site_key"] = __import__("app.turnstile", fromlist=["site_key"]).site_key
templates.env.globals["ideas_token"] = contact.issue_token     # the daily-finds signup boxes (app/reporters.py)   # readable entity URLs (app/slugs.py)
templates.env.globals.update(ga_id=GA_MEASUREMENT_ID)   # Google Analytics tag in base.html (prod only)
from app import record_count as _record_count  # noqa: E402 - the home page's record total (owner, 2026-11-13)
templates.env.globals.update(record_count=_record_count.total, record_short=_record_count.short)
templates.env.globals.update(asset_version=_asset_version(), site_url=SITE_URL, github_url=GITHUB_URL, info_email=INFO_EMAIL,
                             corrections_email=CORRECTIONS_EMAIL,
                             coverage=queries.coverage, propublica_filing=propublica_filing, current_year=current_year,
                             search_types=SEARCH_TYPES, boards=boards, nl_examples=NL_EXAMPLES_HOME)
# nginx serves /static in production; this is for local runs.
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
limiter = RateLimiter(rate=10, burst=300)   # 2026-12-05: was about 1 a second; one high ceiling (owner, urgent)

STATIC_PAGES = {"/": "index.html", "/about": "about.html", "/data": "data.html", "/privacy": "privacy.html",
                "/terms": "terms.html", "/support": "support.html", "/team": "team.html",
                "/how-to-use": "how_to_use.html", "/stories": "stories.html"}
_STATE = re.compile(r"^[A-Za-z]{2}$")
_ORG_SUFFIX = re.compile(r"\s+(inc|incorporated|corp|corporation|co|company|llc|ltd|foundation|fund|trust|"
                         r"association|assn|society)$")
_EIN = re.compile(r"^\s*\d{2}-?\d{7}\s*$")


# Query parameters that never belong in a shared or canonical address: ad/referral tracking and one-time notices.
QUERY_DROP = {"fbclid", "gclid", "msclkid", "dclid", "mc_cid", "mc_eid", "ref", "canceled", "sent", "error",
              "moved"}  # moved: the one-time new-address notice (base.html), never part of the page's URL
# Parameters that only re-order or re-arrange the same rows: kept in shared links, left out of the canonical link
# so search engines see one page, not one per sort order.
QUERY_PRESENTATION = {"sort", "dir", "view", "more", "seen"}


def page_queries(request: Request) -> tuple[str, str]:
    """(share_query, canonical_query) for the page being rendered: the request's own query string without
    tracking or one-time parameters and blanks; the canonical one also without presentation parameters."""
    items = [(k, v) for k, v in request.query_params.multi_items()
             if v.strip() and k not in QUERY_DROP and not k.startswith("utm_")]
    return urlencode(items), urlencode([(k, v) for k, v in items if k not in QUERY_PRESENTATION])


def render(request: Request, name: str, /, status_code: int = 200, **ctx) -> HTMLResponse:
    share, canonical = page_queries(request)
    ctx.setdefault("share_query", share)
    ctx.setdefault("entity_choose", getattr(request.state, "entity_choose", None))     # the "which one did you mean" div (app/company_route.py)
    ctx.setdefault("entity_choose_money", getattr(request.state, "entity_choose_money", None))
    ctx.setdefault("entity_alt", getattr(request.state, "entity_alt", None))      # one-line other reading (app/company_route.py)
    ctx.setdefault("chat_note", getattr(request.state, "chat_note", None))        # "reading this as a follow-up" (app/chat.py)
    ctx.setdefault("canonical_query", canonical)
    if status_code == 200 and not name.startswith("_"):
        from app import autoexplain
        if autoexplain.is_entity(request.url.path):          # the cached explanation, in the HTML (owner, 2026-11-08)
            ctx.setdefault("auto_entity", True)
            ctx.setdefault("auto_explanation", autoexplain.cached_for(request.url.path))
            ctx.setdefault("auto_deep", autoexplain.cached_for(request.url.path, "deep"))
    resp = templates.TemplateResponse(request, name, ctx, status_code=status_code)
    if status_code == 200 and not name.startswith("_"):
        from app import chat
        chat.apply(request, resp)                             # the conversation so far (cookie; owner, 2026-11-28)
        from app import slugs
        body = resp.body.decode("utf-8")
        new = slugs.rewrite_links(body)
        if new != body:
            resp.body = new.encode("utf-8")
            resp.headers["content-length"] = str(len(resp.body))
    return resp


def _int(v, lo=None, hi=None):
    try:
        n = int(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None
    if lo is not None and n < lo or hi is not None and n > hi:
        return None
    return n


def place_filters(request: Request) -> dict:
    """State and city for firm and DAF search (the search box's "More options")."""
    qp = request.query_params
    state = (qp.get("state") or "").strip()
    city = re.sub(r"[^A-Za-z .'-]", "", qp.get("city") or "").strip()[:60]
    from app import categories
    return {"state": state.upper() if _STATE.match(state) else None, "city": city or None,
            "ntee": categories.clean_ntee(qp.get("ntee")), "furp": categories.clean_furp(qp.get("furp")),   # owner, 2026-11-05
            "fd_cat": categories.clean_fd(qp.get("fd_cat")), "fund": categories.clean_fund(qp.get("fund"))}


def search_filters(request: Request) -> dict:
    qp = request.query_params
    state = (qp.get("state") or "").strip()
    return {
        "state": state.upper() if _STATE.match(state) else None,
        "year_from": _int(qp.get("year_from"), 1990, 2100),
        "year_to": _int(qp.get("year_to"), 1990, 2100),
        "title": (qp.get("title") or "").strip()[:100] or None,
        "min_comp": _int(qp.get("min_comp"), 0),
        "org": (qp.get("org") or "").strip()[:100] or None,
        "ntee": __import__("app.categories", fromlist=["x"]).clean_ntee(qp.get("ntee")),   # category filters (owner, 2026-11-05)
        "furp": __import__("app.categories", fromlist=["x"]).clean_furp(qp.get("furp")),
        "fd_cat": __import__("app.categories", fromlist=["x"]).clean_fd(qp.get("fd_cat")),    # Form D category and fund type
        "fund": __import__("app.categories", fromlist=["x"]).clean_fund(qp.get("fund")),
    }


BAND_NAMES = {1: "exact", 2: "middle_name_or_initial", 3: "similar"}

# Search runs its four parts (people, institutions, contractors, organizations) at once.
_search_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="search")


# Limits that keep one visitor from paging through the whole index.
MAX_QUERY = 100      # characters
MAX_PAGE = 20        # 50 per page: the first 1,000 results
MAX_BOARD_PAGE = 200
CSV_MAX_ROWS = 10_000


def _who_summary(q: str, state):
    from app import who
    return who.summary(q, state)


def run_searches(q: str, filters: dict, page: int):
    return _cached_searches(q, tuple(sorted(filters.items())), page)


@ttl_lru()
def _cached_searches(q: str, filters: tuple, page: int):
    filters = dict(filters)
    people = _search_pool.submit(queries.search_people, q, filters, page, with_fund=True)
    if page > 1:
        return people.result(), [], [], [], []
    others = [_search_pool.submit(fn, q) for fn in (queries.search_institutions, queries.search_contractors)]
    orgs = _search_pool.submit(queries.search_orgs, q, ntee=filters.get("ntee"), furp=filters.get("furp"))
    schools = _search_pool.submit(_schools, q)
    return (people.result(), others[0].result(), others[1].result(), orgs.result(), schools.result())


def _alias(q: str) -> dict | None:
    try:
        from app import aliases
        return aliases.lookup(q)
    except Exception:  # noqa: BLE001 - an extra; never fail a search
        return None


def _alt(q: str) -> dict | None:
    try:
        from app import aliases
        alt = aliases.alt_matches(q)
    except Exception:  # noqa: BLE001 - an extra; never fail a search
        return None
    return alt


def _name_pairs(q: str) -> list[dict]:
    try:
        from app import aliases
        return aliases.name_pairs(q)
    except Exception:  # noqa: BLE001 - an extra; never fail a search
        return []


def _pair_orgs(pairs: list[dict], skip: set) -> list[dict]:
    try:
        from app import aliases
        return aliases.pair_orgs(pairs, skip)
    except Exception:  # noqa: BLE001 - an extra; never fail a search
        return []


def _schools(q: str) -> list[dict]:
    try:
        return colleges.search(q, 5) + districts_mod.search(q, 5)
    except Exception:  # noqa: BLE001 - schools are an extra; never fail a search
        log.exception("search: schools")
        return []


cached_person = ttl_lru()(queries.person)
cached_aff_split = ttl_lru()(affiliation.split)
cached_aff_check = ttl_lru()(affiliation.check)
cached_firms = ttl_lru()(queries.search_firms)
cached_org = ttl_lru()(queries.org)


# --- pages --------------------------------------------------------------------

@app.get("/about", response_class=HTMLResponse)
@app.get("/data", response_class=HTMLResponse)
@app.get("/privacy", response_class=HTMLResponse)
@app.get("/terms", response_class=HTMLResponse)
@app.get("/team", response_class=HTMLResponse)
@app.get("/how-to-use", response_class=HTMLResponse)
@app.get("/stories", response_class=HTMLResponse)
def static_page(request: Request):
    return render(request, STATIC_PAGES[request.url.path])


def donate_monthly_amounts():
    from app.donate import MONTHLY
    return MONTHLY


@app.get("/donate", response_class=HTMLResponse)
def donate_page(request: Request):
    """Donate (owner, 2026-12-03): a short pitch, one Stripe Payment Link button (placeholder until the real link is set in
    config: DONATE_PAYMENT_LINK), plain tax-status text. /support keeps its own Checkout buttons."""
    link = DONATE_PAYMENT_LINK if DONATE_PAYMENT_LINK.startswith("https://") else ""
    return render(request, "donate.html", link=link, tax_text=DONATE_TAX_TEXT, email=DONATE_EMAIL, monthly=donate_monthly_amounts())


@app.get("/collective")
def collective_old():
    return RedirectResponse("/team/collective", status_code=301)


@app.get("/team/collective", response_class=HTMLResponse)
def collective_page(request: Request):
    return render(request, "collective.html", intro=COLLECTIVE_INTRO, countries=COLLECTIVE_COUNTRIES)


@app.get("/support", response_class=HTMLResponse)
def support_page(request: Request, canceled: int = 0, other: str = "", error: str | None = None,
                 status_code: int = 200):
    return render(request, "support.html", status_code=status_code, enabled=support.enabled(),
                  monthly=support.MONTHLY, once=support.ONCE, dollars=support.dollars, portal_url=support.PORTAL_URL,
                  other_min=support.OTHER_MIN, other_max=support.OTHER_MAX,
                  other=other if other in ("monthly", "once") else "", canceled=bool(canceled), error=error)


support_limit = contact.HourlyLimit(30)


@app.post("/support/checkout")
async def support_checkout(request: Request):
    """A Support button: create a Stripe Checkout Session and send the browser to it."""
    body = (await request.body())[:2000].decode("utf-8", "replace")
    form = {k: v[0] for k, v in parse_qs(body).items()}
    kind = form.get("kind", "")
    other = "amount_dollars" in form
    if not support.enabled() or kind not in ("monthly", "once"):
        return RedirectResponse("/support", status_code=303)
    if "other" in form and not other:               # the Other button without JavaScript: show its form inline
        return RedirectResponse(f"/support?other={kind}#other-{kind}", status_code=303)
    amount = support.other_cents(kind, form["amount_dollars"]) if other else support.valid(kind, form.get("amount"))
    if amount is None and other:
        return support_page(request, other=kind, status_code=400,
                            error=f"Please enter an amount from {support.dollars(support.OTHER_MIN)} to "
                                  f"{support.dollars(support.OTHER_MAX)}.")
    if amount is None:
        return RedirectResponse("/support", status_code=303)
    if not support_limit.allow(_client_ip(request)):
        return support_page(request, error="Too many attempts from your connection. Please try again later.",
                            status_code=429)
    try:
        url = await run_in_threadpool(support.checkout_url, kind, amount, other)
    except Exception:  # noqa: BLE001 - Stripe down or not set up: say so, never a 500
        log.exception("support: creating a checkout session")
        return support_page(request, error="Payments are not available right now. Please try again later, or "
                                           "get in touch below.", status_code=502)
    analytics.event(request, "support_checkout", {"kind": kind, "amount": amount, "other": other})
    return RedirectResponse(url, status_code=303)


@app.get("/support/thanks", response_class=HTMLResponse)
def support_thanks(request: Request):
    return render(request, "support_thanks.html", portal_url=support.PORTAL_URL)


@app.post("/stripe/webhook", include_in_schema=False)
async def stripe_webhook(request: Request):
    """Stripe events for the Support page, verified with the webhook signing secret."""
    payload = await request.body()
    try:
        await run_in_threadpool(support.handle_webhook, payload, request.headers.get("stripe-signature"))
    except support.SupportError:
        log.error("stripe webhook: STRIPE_WEBHOOK_SECRET is not set")
        return JSONResponse({"error": "not configured"}, status_code=503)
    except Exception as e:  # noqa: BLE001 - bad signature or payload
        log.warning("stripe webhook rejected: %s", type(e).__name__)
        return JSONResponse({"error": "invalid"}, status_code=400)
    return JSONResponse({"received": True})


# --- home page --------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request, more: int = 0, seen: str = ""):
    """Home page with "Interesting Insights" (app/ideas.py): FIRST (5) at random from the nightly pool, then a link to
    /today for more (owner, 2026-10-23). A shared link (?seen=ids) shows the same ones.
    A plain anonymous visit is answered from the pre-rendered snapshot (app/homesnap.py, rebuilt every 5 minutes and when something on the
    page changes; nginx serves the same file without reaching here). No snapshot, a query string or a session cookie: the live page below."""
    if not request.scope.get("homesnap_build"):
        from app import homesnap
        snap = homesnap.response(request)
        if snap is not None:
            return snap
    from app import ideas as home_ideas
    shown = home_ideas.parse_seen(seen)[:home_ideas.MAX_TOTAL]
    remembered = home_ideas.parse_seen(request.cookies.get(home_ideas.COOKIE))[:home_ideas.MAX_TOTAL]
    if more:
        ids = shown + home_ideas.more_ids(shown)
    else:
        ids = shown or remembered or home_ideas.first_ids()     # a link's list, else this session's, else at random
    items = home_ideas.fetch(ids[:home_ideas.FIRST])
    today_day, today_items = home_ideas.pool_items(limit=home_ideas.DAY_PAGE)
    from app import seo, tryit
    try:
        tries = tryit.today()                # three things to try, new every day (owner, 2026-11-28)
    except Exception:  # noqa: BLE001
        log.exception("tryit")
        tries = []
    resp = render(request, "index.html", ideas=items, tries=tries, idea_groups=home_ideas.group(items),
                  today_count=len(today_items), seo={"jsonld": seo.website()})
    if more or shown:          # remember this visitor's list for the session (no expiry: gone when the browser closes)
        resp.set_cookie(home_ideas.COOKIE, ".".join(str(i["id"]) for i in items), httponly=True, samesite="lax",
                        secure=SITE_URL.startswith("https://"))
    return resp


# --- contact form ---------------------------------------------------------------

contact_limit = contact.HourlyLimit()


def _contact_form(request: Request, form: dict | None = None, errors: list | None = None, status_code: int = 200):
    return render(request, "contact.html", status_code=status_code, sent=False, failed=False,
                  form=form or {}, errors=errors or [], topics=contact.TOPICS, token=contact.issue_token())


@app.get("/contact", response_class=HTMLResponse)
def contact_page(request: Request, sent: int = 0, topic: str = "", subject: str = ""):
    if sent:
        return render(request, "contact.html", sent=True, failed=False, form={}, errors=[])
    topic = contact.TOPICS[0] if topic == "Corrections" else topic      # /contact?topic=Corrections: report a wrong match
    form = {"topic": topic} if topic in contact.TOPICS else {}
    if subject and topic == contact.TOPICS[0]:
        form["message"] = subject[:200] + "\n\nWhat looks wrong, and why?\n"
    return _contact_form(request, form or None)


@app.post("/contact", response_class=HTMLResponse)
async def contact_submit(request: Request):
    body = (await request.body())[:40000].decode("utf-8", "replace")
    raw = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
    if contact.is_bot(raw):
        # Honeypot or too fast: drop it, but look like it worked.
        return RedirectResponse("/contact?sent=1", status_code=303)
    form, errors = contact.validate(raw)
    if errors:
        return _contact_form(request, form, errors, status_code=400)
    ip = _client_ip(request)
    if not contact_limit.allow(ip):
        return _contact_form(request, form, ["Too many messages from your connection. Please try again in an hour."],
                             status_code=429)
    if not await run_in_threadpool(contact.send, form, ip):
        return render(request, "contact.html", status_code=502, sent=False, failed=True, form={}, errors=[])
    analytics.event(request, "contact_submit", {"topic": form["topic"]})
    return RedirectResponse("/contact?sent=1", status_code=303)


join_limit = contact.HourlyLimit()


def _join_form(request: Request, form: dict | None = None, errors: list | None = None, status_code: int = 200, sent: bool = False):
    return render(request, "join.html", status_code=status_code, sent=sent, form=form or {}, errors=errors or [],
                  token=contact.issue_token())


@app.get("/join", response_class=HTMLResponse)
def join_page(request: Request, sent: int = 0):
    return _join_form(request, sent=bool(sent))


@app.post("/join", response_class=HTMLResponse)
async def join_submit(request: Request):
    body = (await request.body())[:60000].decode("utf-8", "replace")
    raw = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
    if contact.is_bot(raw):                                     # honeypot or too fast: drop it, but look like it worked
        return RedirectResponse("/join?sent=1", status_code=303)
    form, errors = alliance.validate(raw)
    if errors:
        return _join_form(request, form, errors, status_code=400)
    if not join_limit.allow(_client_ip(request)):
        return _join_form(request, form, ["Too many applications from your connection. Please try again in an hour."], status_code=429)
    if not await run_in_threadpool(alliance.submit, form):
        return _join_form(request, form, ["Sorry, that didn't go through. Please try again in a few minutes."], status_code=502)
    analytics.event(request, "alliance_apply", {})
    return RedirectResponse("/join?sent=1", status_code=303)


def search_results(request: Request, q: str, page: int = 1, chosen: str = "ask", nl_note=None) -> dict:
    """Everything a results page shows for a name, in three folding groups (owner, 2026-11-02): SEC Form D and
    Form ADV first, then the 990s, then state business registrations, trademarks, patents and schools. Used by
    /search (search.html) and by /how-to-spot-a-fake, which shows the last two groups under its own SEC check."""
    filters = search_filters(request)
    # A person at an organization ("Tony Yang Mucker", "Tony Yang, Mucker Capital"): the people search runs on the
    # name, and the page leads with whether any filing lists them there (app/affiliation.py).
    aff_split = None if request.query_params.get("noaff") else cached_aff_split(q)
    q_people = aff_split[0] if aff_split else q
    aff = cached_aff_check(*aff_split) if aff_split and page == 1 else None
    people, institutions, contractors, orgs, schools = run_searches(q_people, filters, page)
    fd_cat, fund = filters.get("fd_cat"), filters.get("fund")      # Form D category filters (owner, 2026-11-05)
    formd_issuers = corporate.search_formd(q, fd_cat=fd_cat, fund=fund) if page == 1 else []
    forder = request.query_params.get("forder") or request.cookies.get("furp_forder") or "new"
    formd_fam = corporate.formd_families(q, newest_first=(forder != "old")) if page == 1 and formd_issuers and not (fd_cat or fund) else None
    formd_people = corporate.search_formd_people(q_people) if page == 1 else []
    from app import ipos as ipos_mod
    ipo_hits = ipos_mod.search(q, 10) if page == 1 else []      # IPO registrants (S-1, F-1) by name (owner, 2026-11-12)
    ukco_hits = ukco_mod.search(q, 10) if page == 1 else []      # UK companies (Companies House) by name or number (owner, 2026-11-14)
    from app import otherdata as otherdata_mod
    other_hits = otherdata_mod.search(q) if page == 1 else []   # every other dataset with a name in xref_names (owner, 2026-12-20)
    from app import de_reg as de_mod
    de_hits = de_mod.search_companies(q, 1, 10)[1] if page == 1 else []      # German companies (OffeneRegister, 2017-2019) (owner, 2026-12-20)
    de_people = de_mod.search_people(q, 8) if page == 1 else []
    gleif_hits = gleif_mod.search_hits(q, 10) if page == 1 else []   # legal entities with an LEI (GLEIF), any country (owner, 2026-12-20)
    uk_hits = uk_mod.search(q, 10) if page == 1 else []         # UK charities (Charity Commission register) by name or number (owner, 2026-11-14)
    from app import registrations
    reg_firms = registrations.search_firms(q) if page == 1 else []
    from app import business
    biz_rows = business.search_local(q, limit=10) if page == 1 else []
    from app import patents as patmod, trademarks as tmmod
    ipsearch = patmod.search(q) if page == 1 else None          # patent numbers, assignees, inventors
    tmsearch = tmmod.search(q) if page == 1 else None           # marks, serial numbers, owners
    alt_match = None if _alias(q) else _alt(q)
    # Abbreviations and full names (app/aliases.name_pairs): "IBM" also searches International Business Machines and
    # the reverse. Organizations by the other name come after the ones named exactly what was typed.
    name_pairs = _name_pairs(q) if page == 1 else []
    if alt_match and alt_match.get("chapter") and formd_issuers:
        alt_match = None        # "geek ventures": Form D issuers by that name, not a "GEEK" acronym plus a chapter
    # Organizations whose name is what was typed (give or take Inc, Foundation...) go above the people.
    typed = normalize_org(q)
    named_orgs = [o for o in orgs if _ORG_SUFFIX.sub("", o.get("name_norm") or normalize_org(o["name"] or "")) == typed
                  or (o.get("name_norm") or "") == typed]
    # A misspelled organization name ("memorial sloan kettring"): the closest one, offered at the top, since the
    # organizations table is below the people.
    pair_orgs = _pair_orgs(name_pairs, {o["ein"] for o in named_orgs}) if name_pairs else []
    org_dym = None
    if not named_orgs and orgs and len(typed.split()) >= 2:
        import difflib
        top = orgs[0]
        nn = top.get("name_norm") or ""
        if nn != typed and difflib.SequenceMatcher(None, typed, nn[:len(typed) + 3]).ratio() >= 0.8:
            org_dym = top
    # A full name that matched exactly comes first: a short-name match on only its first word or two ("Michael"
    # for "michael olenick") is a partial match, shown after the people instead of above them.
    alt_later = bool(alt_match and alt_match.get("chapter") and ((people.get("bands") or {}).get("exact") or named_orgs))
    on_boards = {
        "person": boards.counts("person", [r["id"] for r in people["results"] if not r.get("fund")]),
        "org": boards.counts("org", [o["ein"] for o in orgs]),
        "vendor": boards.counts("vendor", [c["vendor_key"] for c in contractors if c.get("vendor_key")]),
    }
    base = {"q": q, "type": chosen, **{k: v for k, v in filters.items() if v is not None}}
    pages = min(MAX_PAGE, max(1, (people["total"] + queries.PAGE - 1) // queries.PAGE))
    biz_asked = False
    if page == 1 and not biz_rows and not people.get("total") and not orgs and not contractors and not institutions \
            and not schools and not formd_issuers and not formd_people and not reg_firms and len(q) >= 3:
        # Nothing anywhere: ask the states' registry APIs (each name once a month per state; results kept).
        try:
            from loader import business_registry
            business_registry.lookup(q, status=lambda m: None, timeout=5)
            biz_rows, biz_asked = business.search_local(q, limit=10), True
        except Exception:  # noqa: BLE001
            pass
    public_co = None
    if page == 1 and len(q) >= 3 and not people.get("total") and not orgs:
        try:
            from app import company_route
            _pc = company_route.match_company(q, fuzzy=False)
            public_co = _pc if _pc and _pc["how"] in ("exact", "prefix") else None
        except Exception:  # noqa: BLE001
            public_co = None
    who_sum = _who_summary(q_people, filters.get("state")) if page == 1 else None      # every other record naming this person (owner, 2026-11-29)
    return dict(q=q, page=page, pages=pages, filters=filters, public_co=public_co, people=people, who_sum=who_sum, search_type=chosen,
                  institutions=institutions, contractors=contractors, orgs=orgs, on_boards=on_boards,
                  named_orgs=named_orgs, org_dym=org_dym, nl_note=nl_note, schools=schools, alias=_alias(q),
                  formd_issuers=formd_issuers, formd_people=formd_people, formd_fam=formd_fam,
                  reg_firms=reg_firms, biz_rows=biz_rows, name_pairs=name_pairs, pair_orgs=pair_orgs, biz_asked=biz_asked, alt=alt_match, alt_later=alt_later, forder=forder,
                  ipsearch=ipsearch, tmsearch=tmsearch, aff=aff, q_people=q_people, ipo_hits=ipo_hits, uk_hits=uk_hits, ukco_hits=ukco_hits, gleif_hits=gleif_hits, other_hits=other_hits, de_hits=de_hits, de_people=de_people, de=de_mod,
                  aff_answer=affiliation.answer_text(aff) if aff else None,
                  page_url=lambda p: "/search?" + urlencode({**base, "page": p}),
                  dym_url=lambda name: "/search?" + urlencode({"q": name}))


@app.get("/search", response_class=HTMLResponse)
def search(request: Request, q: str = "", type: str = "ask", page: int = Query(1, ge=1)):
    t0 = time.monotonic()
    raw = q.strip()[:ask.MAX_QUESTION]
    q, page = q.strip()[:MAX_QUERY], min(page, MAX_PAGE)
    if type == "nearby":      # More options: Nearby + Similar (app/nearby.py), with Near (else City, State) and Within
        qp = request.query_params
        near = (qp.get("near") or "").strip() or ", ".join(x for x in ((qp.get("city") or "").strip(),
                                                                          (qp.get("state") or "").strip()) if x)
        return RedirectResponse("/nearby?" + urlencode([(k, v) for k, v in (("like", q), ("near", near),
                                                                              ("miles", qp.get("miles") or "")) if v]),
                                status_code=302)
    if type == "ask" and page == 1 and raw and request.query_params.get("nl") != "0" and not _EIN.match(raw):
        from app import chat          # a follow-up leans on the last subject (owner, 2026-11-28)
        try:
            fu = chat.followup(request, raw)
        except Exception:  # noqa: BLE001 - never fail a search over the conversation
            log.exception("chat followup")
            fu = None
        if fu and fu.get("go"):
            return RedirectResponse(fu["go"], status_code=302)
        if fu and fu.get("q"):
            raw = q = fu["q"][:MAX_QUERY]
            request.state.chat_note = {"text": f"Reading this as a follow-up about {fu['name']}.",
                                       "url": "/chat?clear=1", "tail": "Start over"}
    if type == "ask" and page == 1 and raw and request.query_params.get("nl") != "0" and not _EIN.match(raw):
        from app import tryit         # "Tell me about Walmart": a listed company goes to its profile; else the name is searched
        _about = tryit.about_entity(raw)
        if _about:
            try:
                from app import company_route
                _co = company_route.match_company(_about, fuzzy=False)
                if _co and _co["how"] == "exact" and not company_route.resolve(_about):
                    return RedirectResponse(f"/s1/{_co['cik']}?q=" + quote(raw), status_code=302)
            except Exception:  # noqa: BLE001
                log.exception("about company")
            raw = q = _about[:MAX_QUERY]
    nl_note = nl_parsed = None
    chosen = type if type in ("ask", "name") else "ask"   # which of the two people searches to show as selected
    # Usage stats: first pages only; /ask records its own fallbacks before redirecting here with nl=0.
    counted = page == 1 and request.query_params.get("nl") != "0"
    if type == "ask" and page == 1 and raw and request.query_params.get("nl") != "0":      # UK charity questions (app/uk_charities.py)
        _uk_to = ukco_mod.nl_route(raw) or uk_mod.nl_route(raw)
        if _uk_to:
            return RedirectResponse(_uk_to, status_code=302)
    if type == "ask" and page == 1 and raw and request.query_params.get("nl") != "0" and not _EIN.match(raw):
        _er = entity_route(request, raw)
        if _er:
            return _er
    # Plain text (the default): a sentence goes through natural-language search; a plain name
    # never leaves the server. Name always searches names directly.
    if type == "ask" and page == 1 and request.query_params.get("nl") != "0" and raw \
            and not ask.is_plain_name(raw) and not _EIN.match(raw):
        resp, parsed = nl_search(request, raw)
        if resp:
            return resp
        nl_parsed = parsed
        nl_note = parsed.get("reason") if parsed.get("intent") == "unknown" and parsed.get("how") != "skipped" else None
        type = "name"
    nl_note = nl_note or request.query_params.get("note") or None
    asked, ai_boards = q, []
    if nl_note in plain_words.AI_OUT and q:               # no AI answer: search the name in the question instead (owner, 2026-12-24)
        ai_boards = plain_words.leaderboards(q) if page == 1 else []
        q = plain_words.subject(q)[:MAX_QUERY]
    place = place_filters(request)
    if not q and not (type in ("firm", "daf") and any(place.values())):   # a place or a category alone lists firms
        return RedirectResponse("/", status_code=302)
    # An EIN (12-3456789 or 123456789) goes straight to that organization.
    if _EIN.match(q):
        ein = re.sub(r"\D", "", q)
        if queries.org_exists(ein):
            return RedirectResponse(f"/org/{ein}", status_code=302)
    if type not in SEARCH_TYPE_KEYS:
        type = SEARCH_TYPES[0][0]
    if type == "boards":
        if counted:
            analytics.search(request, q, "boards", ms=(time.monotonic() - t0) * 1000)
        return RedirectResponse("/boards?" + urlencode({"q": q}), status_code=302)
    if type in ("firm", "daf"):
        # Only the filters the firm query takes: the Form D ones (fd_cat, fund) narrow the Form D issuers elsewhere
        # (a 500 on every Firm and DAF search from 2026-11-05 until this, 2026-11-06).
        firms = cached_firms(q, page, daf_only=type == "daf",
                             **{k: v for k, v in place.items() if k in ("state", "city", "ntee", "furp")})
        if counted:
            analytics.search(request, q or "(place only)", type, results=firms.get("total", len(firms.get("rows") or [])),
                             ms=(time.monotonic() - t0) * 1000)
        keep = {"q": q, "type": type, **{k: v for k, v in place.items() if v}}
        return render(request, "search_firms.html", q=q, page=page, search_type=type, place=place, **firms,
                      page_url=lambda p: "/search?" + urlencode({**keep, "page": p}))
    ctx = search_results(request, q, page, chosen, nl_note)
    ctx["ai_boards"] = ai_boards
    ctx["docs"] = _space_docs.search_for_request(request, q)      # documents from the FURP space (per viewer: never cached)
    try:        # the places behind the results (app/census.py; owner, 2026-11-13): never fails the page
        ctx["places"] = census_mod.places_for_search(q, ctx) if page == 1 else None
    except Exception:  # noqa: BLE001
        log.exception("census: places for search")
        ctx["places"] = None
    if counted:
        fell_back = bool(nl_parsed) and nl_parsed.get("intent") != "plain"
        analytics.search(request, asked, "nl" if fell_back else "plain" if chosen == "ask" else "name",
                         intent=nl_parsed.get("intent") if fell_back else None,
                         results=ctx["people"]["total"] + len(ctx["orgs"]) + len(ctx["contractors"]) + len(ctx["institutions"]),
                         fallback=fell_back, reason=nl_parsed.get("reason") if fell_back else None,
                         ms=(time.monotonic() - t0) * 1000)
    resp = render(request, "search.html", **ctx)
    if request.query_params.get("forder") in ("old", "new"):
        resp.set_cookie("furp_forder", request.query_params["forder"], max_age=365 * 86400, samesite="lax", httponly=True)
    return resp


# --- leaderboards ---------------------------------------------------------------

def board_filters(request: Request) -> dict:
    qp = request.query_params
    state = (qp.get("state") or "").strip()
    form = (qp.get("form") or "").strip().upper().replace("-", "")
    return {"year": _int(qp.get("year"), 1990, 2100), "form": form if form in boards.FORMS else None,
            "state": state.upper() if _STATE.match(state) else None,
            "all": 1 if qp.get("all") == "1" else None,   # per-organization boards: every organization-year
            "sort": (qp.get("sort") or "")[:40] or None, "dir": "asc" if qp.get("dir") == "asc" else None,
            # Payroll and school boards: dropdowns, toggles and the name box (validated in boards._where).
            **{k: (qp.get(k) or "").strip()[:80] or None for k in BOARD_EXTRA_FILTERS}}


BOARD_EXTRA_FILTERS = ("sport", "source", "head", "control", "sector", "has_orgs", "international", "country", "q",
                       "view")    # view: the Schools Report Card topic (schools_hub.VIEWS); never a SQL filter


def _board_or_404(slug: str) -> boards.Board:
    board = boards.get(slug)
    if not board:
        raise HTTPException(404)
    return board


@app.get("/boards", response_class=HTMLResponse)
def boards_index(request: Request, q: str = ""):
    q = q.strip()[:MAX_QUERY]
    meta = boards.meta()
    tops = {}
    for b in boards.visible():
        try:
            tops[b.slug] = boards.top(b, 3) if b.slug in meta else []
        except Exception:  # noqa: BLE001 - view not built yet
            tops[b.slug] = []
    return render(request, "boards.html", q=q, results=boards.search(q) if q else None, meta=meta, tops=tops)


def _png_response(board: boards.Board) -> Response:
    meta = boards.meta().get(board.slug)
    rows = boards.top(board, 10) if meta else []
    return Response(sharecard.card(board, rows, meta), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/boards/{slug}.png")
def board_png(slug: str):
    return _png_response(_board_or_404(slug))


def _row_out(board: boards.Board, r: dict, window: str, fields: list[str] | None = None) -> dict:
    """One CSV, JSON or map row, its keys in the page's column order (boards.csv_fields)."""
    out = {k: r.get(k) for k in (fields or boards.csv_fields(board))}
    # Payroll-only people have no page of their own (subject_url NULL): leave the link blank.
    out["subject_url"] = SITE_URL + r["subject_url"] if r.get("subject_url") else None
    out["filing_url"] = f"{SITE_URL}/filing/{r['filing_id']}" if r.get("filing_id") else None
    out["coverage_window"] = window
    return out


def _board_spec(board: boards.Board, filters: dict) -> tuple[str, str] | None:
    return boards.sort_spec(board, filters.get("sort"), filters.get("dir"))


@app.get("/boards/{slug}.csv")
def board_csv(request: Request, slug: str):
    board = _board_or_404(slug)
    if board.slug == event_spending.SLUG:       # its own columns and headers (owner, 2026-11-03)
        return event_spending.csv_response(board, board_filters(request), CSV_MAX_ROWS)
    window = boards.window(boards.meta().get(board.slug))
    filters = board_filters(request)
    fields = boards.csv_fields(board, _board_spec(board, filters))    # the page's column order, sorted column first

    def gen():
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in boards.all_rows(board, filters, limit=CSV_MAX_ROWS):
            row = _row_out(board, r, window, fields)
            row = {k: ("; ".join(map(str, v)) if isinstance(v, list) else v) for k, v in row.items()}
            w.writerow(row)
            if buf.tell() > 65536:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue() + csvfoot.footer(f"/boards/{board.slug}")

    return StreamingResponse(gen(), media_type="text/csv; charset=utf-8",
                             headers=csvfoot.disposition(board.slug))


@app.get("/boards/{slug}", response_class=HTMLResponse)
def board_page(request: Request, slug: str, page: int = Query(1, ge=1)):
    board, page = _board_or_404(slug), min(page, MAX_BOARD_PAGE)
    filters = board_filters(request)
    spec = boards.sort_spec(board, filters["sort"], filters["dir"])
    filters["sort"], filters["dir"] = (spec if spec else (None, None))
    meta = boards.meta().get(board.slug)
    try:
        data = boards.page(board, filters, page) if meta else {"rows": [], "total": 0}
    except psycopg.errors.UndefinedTable:      # registered but its table is not built yet: an empty board, never a 500
        meta, data = None, {"rows": [], "total": 0}
    top_row = data["rows"][0] if data["rows"] and page == 1 and not any(filters.values()) else \
        (boards.top(board, 1) or [None])[0] if meta else None
    base = {k: v for k, v in filters.items() if v}
    pages = min(MAX_BOARD_PAGE, max(1, (data["total"] + board.per_page - 1) // board.per_page))
    per_org = boards.per_org_view(board, filters)
    toggle = {k: v for k, v in base.items() if k != "all"} | ({"all": 1} if per_org else {})
    subject = f"Leaderboard error: {board.title} ({SITE_URL}/boards/{board.slug})"
    report = f"mailto:{CORRECTIONS_EMAIL}?subject={quote(subject)}&body={quote('Which row looks wrong, and why?')}"
    from app import seo as board_seo
    board_csv_url = f"/boards/{board.slug}.csv" + ("?" + urlencode(base) if base else "")
    # The description leads with this view's own top row (a filtered view: its first row, not the board's).
    finding_text = boards.finding(board, data["rows"][0] if data["rows"] and page == 1 else top_row)
    bseo = board_seo.board(board, boards.window(meta) if board.kind == "990" else None, finding_text, filters,
                           board_csv_url, f"/boards/{board.slug}")
    template = event_spending.TEMPLATE if board.slug == event_spending.SLUG else "board.html"
    # A re-sorted view's line quotes the sorted column of its own first row, the table's first figure.
    view_top = data["rows"][0] if data["rows"] and page == 1 else None
    return render(request, template, board=board, meta=meta, filters=filters, page=page, pages=pages,
                  seo=bseo, seo_title=bseo["title"],
                  window=boards.window(meta), years=boards.years(board), report_url=report,
                  finding=boards.finding(board, view_top, spec) if spec else boards.finding(board, top_row), filtered=bool({k for k in base if k not in ("all", "sort", "dir", "view")}), **data,
                  per_org=per_org, toggle_url=f"/boards/{board.slug}" + ("?" + urlencode(toggle) if toggle else ""),
                  sort_spec=spec, sortable=boards.sortable(board),
                  filter_options=boards.filter_options(board) if board.filters else {},
                  payroll_coverage=colleges.coverage() if board.kind in ("payroll", "school") and colleges.available() else None,
                  sort_url=lambda col: f"/boards/{board.slug}?" + urlencode(
                      {**{k: v for k, v in base.items() if k not in ("sort", "dir")}, "sort": col,
                       **({"dir": "asc"} if spec == (col, "desc") else {})}),
                  group=boards.GROUPS.get(board.group), group_boards=boards.group_members(board.group),
                  letters=boards.letters(board) if board.alphabetical and meta and not base else [],
                  page_url=lambda p: f"/boards/{board.slug}?" + urlencode({**base, "page": p}),
                  csv_url=f"/boards/{board.slug}.csv" + ("?" + urlencode(base) if base else ""),
                  shown_columns=schools_hub.view_columns(board, filters.get("view")),
                  school_crumb=schools_hub.crumb(board, filters.get("view")),
                  back_url=f"/boards/{board.slug}" + ("?" + urlencode({k: v for k, v in base.items() if k in ("all", "view")})
                                                      if {k for k in base if k in ("all", "view")} else ""))


# --- natural-language search ---------------------------------------------------------

NL_EXAMPLES = NL_EXAMPLES_HOME
NL_FIELDS = {"intent", "name", "state", "city", "daf_only", "person_a", "person_b", "org", "topic", "scope", "keywords",
             "ntee", "year", "title_contains", "limit", "board", "per_person", "include_related", "sort",
             "institution", "sport", "head_only", "metrics", "year_from", "year_to", "yoy", "cumulative",
             "condition", "metric_a", "metric_b", "threshold", "percent", "describe"}


def _intent_from_form(qp) -> dict:
    """The "edit" form: structured fields straight to the validator, no model call."""
    args = {}
    for k in NL_FIELDS - {"intent"}:
        v = (qp.get(k) or "").strip()
        if not v:
            continue
        if k == "metrics":
            args[k] = [m.strip() for m in v.split(",") if m.strip()]
        elif k in ("threshold", "percent"):
            try:
                args[k] = float(v)
            except ValueError:
                pass
        else:
            args[k] = (int(v) if k in ("year", "limit", "year_from", "year_to") and v.isdigit()
                       else (v == "1") if k in ("daf_only", "per_person", "include_related", "head_only", "yoy",
                                                "cumulative", "lowest_first") else v)
    return ask.validate(qp.get("intent") or "", args)


def intent_key(intent: dict) -> tuple:
    """A hashable cache key for an intent (lists, such as metrics, become tuples)."""
    return tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in intent.items()
                        if k not in ("how", "parse_ms")))


@ttl_lru()
def _cached_nl_run(intent: tuple):
    """Results for an intent (one page of it), kept 60 seconds like the other pages (repeat questions skip the
    database)."""
    d = {k: list(v) if isinstance(v, tuple) else v for k, v in intent}
    return ask.run_page({k: v for k, v in d.items() if k != "page"}, d.get("page") or 1)


def entity_route(request: Request, raw: str):
    """Company or nonprofit (app/company_route.py; owner, 2026-11-24): a redirect to the company profile for a company
    question, the chooser when a bare name is ambiguous, else None with the one-line other reading set on the request."""
    from app import company_route
    pick = request.query_params.get("pick")
    try:
        if pick == "company":
            co = company_route.match_company(raw)
            return RedirectResponse(f"/s1/{co['cik']}?q=" + quote(raw), status_code=302) if co else None
        if pick in ("org", "all"):
            return None
        res = company_route.resolve(raw)
    except Exception:  # noqa: BLE001 - routing never fails the search
        log.exception("company_route")
        return None
    if not res:
        return None
    if res.get("go"):
        return RedirectResponse(res["go"], status_code=302)
    if res.get("choose"):
        request.state.entity_choose = res["choose"]      # shown as a div above the ordinary results, not as a page of its own
        request.state.entity_choose_money = company_route.money
        return None
    request.state.entity_alt = res.get("alt")
    return None


def nl_search(request: Request, q: str, structured: bool = False):
    """Run a natural-language (or edited, structured) search. Returns a response, or None to fall back."""
    t0 = time.monotonic()
    if structured:
        parsed = {**_intent_from_form(request.query_params), "how": "edited"}
    else:
        from app import openrouter_gate
        openrouter_gate.human.set(openrouter_gate.looks_human(request))   # OpenRouter backup: people only
        openrouter_gate.ai_ok.set(openrouter_gate.client_may_use_ai(request))   # no AI call for crawlers or clients without JavaScript
        parsed = ask.parse(q, _client_ip(request))
    if parsed["intent"] == "plain" and not structured and ask.NUMBER_ONLY.match(q) and re.search(r"US|[AB]\d", q, re.I):
        # Written as a patent number ("US 12692125 B2"): the patent itself, not a page of similar names (2026-12-24). A bare number
        # may be something else, so it keeps the results page, where the patent is listed.
        from app import patents as patmod
        pat = patmod.search(q.strip(" \"'"))["patent"]
        if pat:
            analytics.search(request, q, "plain", results=1, ms=(time.monotonic() - t0) * 1000)
            return RedirectResponse(f"/patent/{pat['patent_id']}", status_code=302), parsed
    if parsed["intent"] == "documents" and not structured:
        # Uploaded documents are per reader (marks), so never through the shared result cache (owner, 2026-11-12).
        from app import documents_search
        return documents_search.respond(request, q, parsed, t0), parsed
    if parsed["intent"] == "unknown" and parsed.get("suggestion") and not parsed.get("error") and not structured:
        # The model read the question but no search fits: say so and offer the closest one, rather than run the
        # words as a name search and show unrelated results.
        ask.record((time.monotonic() - t0) * 1000, parsed)
        # recorded since 2026-12-23: this page skipped the count, so failed searches never showed in any report
        analytics.search(request, q, "nl", intent="unknown", fallback=True,
                         reason="no-fit",
                         ms=(time.monotonic() - t0) * 1000)
        return render(request, "search_nl.html", q=q, intent=parsed, result={"kind": "unsupported", "total": 0}, cols=[], sort_note=None,
                      reading=parsed.get("understood") or "your question", edit_url=ask.edit_url, categories=[],
                      category_label=ask.category_label, topics=[], intents=[t["name"] for t in ask.TOOLS
                                                                            if t["name"] != "unknown"],
                      examples=NL_EXAMPLES), parsed
    if parsed["intent"] == "similar_to" and not structured and parsed.get("org"):
        # Safety net (owner, 2026-11-24): the model read "organizations like X" for a question the phrase patterns missed;
        # a major company is answered as a company unless the words say foundation, charity, grants and the like.
        try:
            from app import company_route
            mj = None if company_route.NONPROFIT_RX.search(q) else company_route.major_match(parsed["org"], prefix=False)
        except Exception:  # noqa: BLE001
            mj = None
        if mj:
            return RedirectResponse(f"/s1/{mj['cik']}?" + urlencode({"topic": "peers", "q": q}), status_code=302), parsed
    if parsed["intent"] in ("plain", "unknown"):
        ask.record((time.monotonic() - t0) * 1000, parsed)
        if parsed.get("error") and parsed.get("reason") not in plain_words.AI_OUT:     # "HTTP 503" and the like: the plain search runs
            parsed = {**parsed, "reason": "unavailable"}
        return None, parsed
    pg = (request.query_params.get("page") or "1").strip()
    page = min(ask.MAX_PAGE, max(1, int(pg))) if pg.isdigit() else 1
    try:
        result = _cached_nl_run(intent_key({**parsed, "page": page}))
    except Exception:  # noqa: BLE001 - a bad intent is a fallback, never a 500
        log.exception("nl: running intent %s", parsed.get("intent"))
        return None, {**parsed, "intent": "unknown", "reason": "error"}
    broadened = None
    if result["kind"] == "none":
        # Owner, 2026-11-13: one broader plan before "No results" (a state's ranking becomes the country's, a filter
        # is dropped), said so on the page.
        wider = ask.broaden(parsed)
        if wider:
            try:
                res2 = ask.run(wider)
            except Exception:  # noqa: BLE001
                log.exception("nl: running the broader intent %s", wider.get("intent"))
                res2 = {"kind": "none"}
            if res2.get("kind") not in ("none", "empty", "unsupported") and (res2.get("total") or res2.get("rows")):
                broadened = {"asked": ask.describe(parsed), "shown": ask.describe(wider)}
                result, parsed = res2, wider
    if result["kind"] == "none":
        # Nothing found: say so and offer questions that do return results: census questions (the asked-for measure's
        # first) and a checked suggestion only when it shares at least two words with the question (owner,
        # 2026-11-13: never an unrelated idea), rather than running the words as a name search.
        ask.record((time.monotonic() - t0) * 1000, {**parsed, "how": parsed["how"] + "+nomatch"})
        from app import ideas as home_ideas
        related = home_ideas.related(q or ask.describe(parsed))
        if related and len((set(home_ideas._norm(q or "").split()) - home_ideas._STOP)
                           & (set(home_ideas._norm(related["question"]).split()) - home_ideas._STOP)) < 2:
            related = None
        result = {"kind": "empty", "total": 0, "related": related,
                  "census_ideas": census_mod.suggestions(parsed.get("measure") or parsed.get("area_measure"))}
    if broadened:
        result = {**result, "broadened": broadened}
    # The columns in the order most germane to the question (app/colorder.py; owner, 2026-11-06).
    from app import colorder
    cols = colorder.order(q, result)
    result, sort_note = colorder.resort(result, cols, parsed)     # the rows follow the first column
    # The places behind the rows (app/census.py; owner, 2026-11-13): the counties and cities most of them are in,
    # with the census measures that fit the question. Cached a few minutes; nothing when the census is not loaded.
    places = _places_for(q or ask.describe(parsed), result) if page == 1 else None
    # The short answer on top (app/answer.py): cached ones inline, otherwise fetched by static/site.js. It quotes
    # the figure of the table's first column, so the cache key carries that column.
    from app import answer as nl_answer
    search_url = ask.edit_url(parsed)
    answer_key = nl_answer.key_for(search_url, cols, places)
    answer_html = answer_src = None
    if result["kind"] == "listed_at":
        # Yes or no straight from the filings (app/affiliation.py); no model needed for the short answer.
        from markupsafe import escape
        answer_html = str(escape(result["answer"]))
    elif page == 1 and result["kind"] not in ("empty", "unsupported", "org_choices", "school_choices", "org_unknown"):
        answer_html = nl_answer.cached(answer_key)
        if answer_html is None:
            answer_src = "/ask/answer?" + search_url.split("?", 1)[1] + (("&" + urlencode({"q": q})) if q else "")
    try:
        from app import chat
        subj = parsed.get("org") or parsed.get("name") or ""
        n_rows = result.get("total") or len(result.get("rows") or [])
        chat.note(request, q or ask.describe(parsed), "name" if subj else "", "", subj, "",
                  f"{ask.describe(parsed)}: {n_rows} results")
    except Exception:  # noqa: BLE001
        pass
    resp = render(request, "search_nl.html", q=q, intent=parsed, result=result, reading=ask.describe(parsed),
                  cols=cols, sort_note=sort_note, answer_html=answer_html, answer_src=answer_src, places=places,
                  edit_url=ask.edit_url, page_url=lambda p: ask.edit_url(parsed) + f"&page={p}"
                  + (("&" + urlencode({"q": q})) if q else ""), categories=[("", "Any"), (ask.HIGHER_ED, "Higher education")]
                  + [(k, f"{v} ({k})") for k, v in ask.NTEE_GROUPS.items()], category_label=ask.category_label,
                  topics=["finances", "spending", "grants_made", "grants_received", "daf"],
                  intents=[t["name"] for t in ask.TOOLS if t["name"] != "unknown"], examples=NL_EXAMPLES)
    ask.record((time.monotonic() - t0) * 1000, parsed)
    analytics.search(request, q or "(edited search)", "edit" if structured else "nl", intent=parsed.get("intent"),
                     results=result.get("total", len(result.get("rows") or [])) if result.get("rows") is not None else 1,
                     ms=(time.monotonic() - t0) * 1000)
    return resp, parsed


@app.get("/ask/answer", response_class=HTMLResponse)
def ask_answer(request: Request, q: str = ""):
    """The short plain-English answer for a search (a fragment for static/site.js), from the cache or the model."""
    from app import answer as nl_answer
    parsed = _intent_from_form(request.query_params)
    if parsed.get("intent") in (None, "unknown", "plain"):
        return HTMLResponse("")
    try:
        result = _cached_nl_run(intent_key({**parsed, "page": 1}))
    except Exception:  # noqa: BLE001
        return HTMLResponse("")
    if result.get("kind") in ("none", "unsupported"):
        return HTMLResponse("")
    from app import colorder
    cols = colorder.order(q, result)        # the same order as the page (cached per question)
    result, _ = colorder.resort(result, cols, parsed)
    places = _places_for(q.strip() or ask.describe(parsed), result)      # the same panel the page shows (cached)
    html_out = nl_answer.answer(q.strip()[:ask.MAX_QUESTION] or ask.describe(parsed),
                                nl_answer.key_for(ask.edit_url(parsed), cols, places), result,
                                lead=cols[0]["label"] if cols else None, places=places)
    return HTMLResponse(html_out, headers={"Cache-Control": "private, max-age=3600"})


def _places_for(question: str, result: dict) -> dict | None:
    """The census panel for a result (app/census.py places_for_result); never fails a page."""
    try:
        return census_mod.places_for_result(question, result)
    except Exception:  # noqa: BLE001
        log.exception("census: places for result")
        return None


@app.get("/ask", response_class=HTMLResponse)
def ask_page(request: Request, q: str = ""):
    q = q.strip()[:ask.MAX_QUESTION]
    if q and not request.query_params.get("intent"):
        _er = entity_route(request, q)
        if _er:
            return _er
    if q or request.query_params.get("intent"):
        resp, parsed = nl_search(request, q, structured=bool(request.query_params.get("intent")))
        if resp:
            return resp
        if q:
            analytics.search(request, q, "nl", intent=parsed.get("intent"), fallback=True, reason=parsed.get("reason"))
            return RedirectResponse("/search?" + urlencode({"q": q[:MAX_QUERY], "nl": "0", "note": parsed.get("reason")
                                                            if parsed["intent"] == "unknown" else ""}), status_code=302)
    return render(request, "ask.html", q=q, examples=NL_EXAMPLES, enabled=ask.search_enabled())


@app.get("/contractors", response_class=HTMLResponse)
def contractor_search(request: Request, q: str = "", page: int = Query(1, ge=1)):
    q, page = q.strip()[:MAX_QUERY], min(page, MAX_PAGE)
    rows = queries.search_contractors(q, limit=50, offset=(page - 1) * 50) if q else []
    return render(request, "contractors.html", q=q, rows=rows, page=page,
                  page_url=lambda p: "/contractors?" + urlencode({"q": q, "page": p}))


# --- schools and institutions ------------------------------------------------------------

@app.get("/schools", response_class=HTMLResponse)
def schools_page(request: Request):
    """Schools overview: the three Schools pages with their leaders. /schools used to be the Report Card, so old
    links with a query string (a page, a sort, a filter) go to the Report Card itself."""
    if request.url.query:
        return RedirectResponse(f"/boards/schools?{request.url.query}", status_code=301)
    return render(request, "schools_overview.html", **schools_hub.overview_context())


@app.get("/schools/{section}", response_class=HTMLResponse)
def schools_section(request: Request, section: str):
    if section not in schools_hub.SECTIONS:
        raise HTTPException(404)
    ctx = schools_hub.section_context(section)
    return render(request, "schools_section.html", sections_all=schools_hub.SECTIONS,
                  sl_summary=student_loans.summary() if section == "student-loans" else None, **ctx)


@app.get("/institution/{key}", response_class=HTMLResponse)
def institution_page(request: Request, key: str):
    from app import slugs
    uid = slugs.parse("institution", key)
    unitid = int(uid) if uid else 0
    data = cached_institution(unitid) if uid else None
    if not data:
        raise HTTPException(404)
    moved = slugs.redirect(request, "institution", unitid, data["college"]["name"])
    if moved:
        return moved
    top = colleges.payroll_people(unitid, None, 1, per_page=colleges.TOP_SHOWN)
    return render(request, "institution.html", top=top, undated=colleges.undated_count(unitid), **data)


@app.get("/institution/{unitid}/payroll", response_class=HTMLResponse)
def institution_payroll_page(request: Request, unitid: int, year: str = "", q: str = "",
                             page: int = Query(1, ge=1)):
    data = cached_institution(unitid)
    if not data:
        raise HTTPException(404)
    q = q.strip()[:60]
    page = min(page, MAX_BOARD_PAGE)
    yr = colleges.YEAR_NOT_PUBLISHED if year == colleges.YEAR_NOT_PUBLISHED else _int(year, 1990, 2100)
    people = colleges.payroll_people(unitid, yr, page, q or None)
    pages = max(1, (people["total"] + colleges.PEOPLE_PAGE - 1) // colleges.PEOPLE_PAGE)
    base = {k: v for k, v in {"year": people["year"], "q": q}.items() if v}
    return render(request, "institution_payroll.html", college=data["college"], years=data["years"], data=people,
                  undated=colleges.undated_count(unitid),
                  q=q, page=page, pages=pages,
                  page_url=lambda p: f"/institution/{unitid}/payroll?" + urlencode({**base, "page": p}))


cached_institution = ttl_lru()(colleges.institution)


@app.get("/person/{key}", response_class=HTMLResponse)
def person_page(request: Request, key: str, year: str = "", fragment: int = 0, all: int = 0):
    from app import slugs
    cid = slugs.parse("person", key)
    if not cid:
        raise HTTPException(404)
    cluster_id = int(cid)
    from app import suppress
    if suppress.is_suppressed_person(cluster_id, key):      # the suppression list: 410, no content, noindex
        return suppress.gone()
    data = cached_person(cluster_id, full=not fragment, year=_int(year, 1990, 2100), show_all=bool(all))
    if not data:
        moved = queries.resolve_person(cluster_id)
        if moved and moved != cluster_id:           # straight to the merged person's canonical URL: one redirect
            q = request.url.query
            to = slugs.canonical("person", moved, slugs.names("person", [str(moved)]).get(str(moved)))
            return RedirectResponse(to + (f"?{q}" if q else ""), status_code=301)
        raise HTTPException(404)
    if not fragment:
        moved = slugs.redirect(request, "person", cluster_id, data["cluster"]["display_name"])
        if moved:
            return moved
    # The active tab: a year the person appears in, otherwise "all".
    y = _int(year)
    active = y if y in data["years"] else "all"
    c = data["cluster"]
    if fragment:
        # The search-results popup: header and year tabs only, no page chrome.
        resp = render(request, "_person_tabs.html", active=active, fragment=True, **data)
        resp.headers["Link"] = f'<{SITE_URL}{slugs.canonical("person", cluster_id, data["cluster"]["display_name"])}>; rel="canonical"'
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp
    subject = f"Not the same person: {c['display_name']} ({SITE_URL}/person/{cluster_id})"
    report = f"mailto:{CORRECTIONS_EMAIL}?subject={quote(subject)}&body={quote('Which rows look wrong, and why?')}"
    from app import seo
    extras = {"payroll": colleges.person_payroll(cluster_id), "politics": politics.person_contributions(cluster_id),
              "fedpay": fedspend.person_pay(cluster_id), "secrec": corporate.person_sec(cluster_id),
              "lobbying": lobbying.person_lobbying(cluster_id)}
    meta = seo.person(data, extras, slugs.canonical("person", cluster_id, c["display_name"]),
                      org_names=data.get("org_names"))
    from app import lead as lead_mod
    lead = lead_mod.person(c, data, extras)
    if lead:                                                 # the lead sentence is the meta description; name plus key fact is the title (owner, 2026-12-11)
        meta = {**meta, "description": lead["sentence"], "title": lead["title"]}
    return render(request, "person.html", report_url=report, active=active, fragment=False, seo=meta, lead=lead,
                  **extras, **data)


@app.get("/org/{key}", response_class=HTMLResponse)
def org_page(request: Request, key: str):
    from app import slugs
    ein = slugs.parse("org", key)
    data = cached_org(ein) if ein else None
    if not data:
        raise HTTPException(404)
    moved = slugs.redirect(request, "org", ein, data["org"]["name"])
    if moved:
        return moved
    everyone = queries.org_people([ein]).get(ein, [])
    from app import seo
    extras = {"committees": politics.org_committees(ein), "fed": fedspend.org_awards(ein),
              "formd_rows": corporate.org_formd(ein), "lobby": lobbying.org_lobbying(ein)}
    meta = seo.org(data, everyone, extras, slugs.canonical("org", ein, data["org"]["name"]))
    try:
        connected = queries.org_connected(ein, (data.get("headline") or {}).get("id"))
    except Exception:  # noqa: BLE001 - an extra section; never fail the page
        log.exception("org page: connected for %s", ein)
        connected = []
    try:
        from app import chat
        o = data["org"]
        rev = o.get("latest_total_revenue")
        chat.note(request, "viewed " + o["name"], "org", ein, o["name"], "",
                  f"{o['name']}: " + (f"revenue {money(rev)}" if rev else "nonprofit profile") + (f", {o.get('state')}" if o.get("state") else ""))
    except Exception:  # noqa: BLE001
        pass
    from app import lead as lead_mod
    lead = lead_mod.org(data, everyone, extras)
    if lead:
        meta = {**meta, "description": lead["sentence"], "title": lead["title"]}
    return render(request, "org.html", everyone=everyone, org_institutions=colleges.org_institutions(ein),
                  seo=meta, lead=lead, connected=connected, **extras, **data, **_org_funding(ein))


def _org_funding(ein: str) -> dict:
    """Funders, similar organizations and who funds them, for the org page. Never fails the page."""
    out = {"funders_ready": funders_ready(), "fu": None, "sim": None, "like": None,
           "coverage_years": _coverage_years()}
    if not out["funders_ready"]:
        return out
    try:
        out["fu"] = funders.funders(ein)
        out["sim"] = funders.similar(ein, funders.SIMILAR_MAX)
        out["like"] = funders.funders_like(ein, funders.FUNDERS_LIKE_SHOWN)
    except Exception:  # noqa: BLE001
        log.exception("org page: funders sections for %s", ein)
    return out


GRANT_CSV_FIELDS = ["tax_year", "kind", "recipient_name", "recipient_ein", "city", "state", "amount", "cash_amount",
                    "noncash_amount", "purpose", "foundation_status", "relationship", "source", "filing_url"]


def _grants_year_or_404(ein: str, year: int):
    ein = re.sub(r"\D", "", ein).zfill(9)
    if not queries.org_exists(ein):
        raise HTTPException(404)
    return ein, queries.grants_year(ein, year)


# --- funders, similar organizations, topics -------------------------------------------

@ttl_lru(ttl=60)
def funders_ready() -> bool:
    return funders.available()


def _org_or_404(ein: str) -> dict:
    ein = re.sub(r"\D", "", ein).zfill(9)
    o = queries.org_name(ein)
    if not o:
        raise HTTPException(404)
    return {"ein": ein, **o} if isinstance(o, dict) else {"ein": ein, "name": o}


@app.get("/org/{ein}/funders", response_class=HTMLResponse)
def org_funders_page(request: Request, ein: str, page: int = Query(1, ge=1)):
    o = _org_or_404(ein)
    ready = funders_ready()
    fu = funders.funders(o["ein"], 100, (min(page, 500) - 1) * 100) if ready else {"rows": [], "n_total": 0}
    pages = max(1, (fu["n_total"] + 99) // 100)
    return render(request, "org_funders.html", o=o, ready=ready, fu=fu, page=page, pages=pages,
                  coverage_years=_coverage_years())


@app.get("/org/{ein}/funders.csv")
def org_funders_csv(ein: str):
    o = _org_or_404(ein)
    rows = funders.funders(o["ein"], None)["rows"] if funders_ready() else []
    buf = io.StringIO()
    cols = ["grantor_ein", "grantor_name", "grantor_kind", "match", "fuzzy_names", "years", "n_grants", "total",
            "last_year", "last_amount"]
    w = csv.writer(buf)
    w.writerow(cols + ["grantor_url"])
    for r in rows:
        w.writerow([("; ".join(map(str, r[c])) if isinstance(r[c], list) else r[c]) for c in cols]
                   + [f"{SITE_URL}/org/{r['grantor_ein']}"])
    return Response(buf.getvalue() + csvfoot.footer(f"/org/{o['ein']}/funders"), media_type="text/csv",
                    headers=csvfoot.disposition(f"org-{o['ein']}-funders"))


@app.get("/org/{ein}/funders/{grantor}", response_class=HTMLResponse)
def org_funder_grants(request: Request, ein: str, grantor: str):
    o = _org_or_404(ein)
    grantor = re.sub(r"\D", "", grantor).zfill(9)
    resp = render(request, "_funder_grants.html", grants=funders.funder_grants(o["ein"], grantor) if funders_ready() else [])
    resp.headers["Link"] = f'<{SITE_URL}/org/{o["ein"]}/funders>; rel="canonical"'
    return resp


@app.get("/org/{ein}/similar", response_class=HTMLResponse)
def org_similar_page(request: Request, ein: str, state: int = 0):
    o = _org_or_404(ein)
    ready = funders_ready()
    sim = funders.similar(o["ein"], funders.SIMILAR_MAX, state_only=bool(state)) if ready else {"me": None, "rows": []}
    return render(request, "org_similar.html", o=o, ready=ready, sim=sim, state_only=bool(state))


@app.get("/org/{ein}/funders-like", response_class=HTMLResponse)
def org_funders_like_page(request: Request, ein: str):
    o = _org_or_404(ein)
    ready = funders_ready()
    like = funders.funders_like(o["ein"]) if ready else {"rows": [], "n_similar": 0}
    return render(request, "org_funders_like.html", o=o, ready=ready, like=like)


# --- Nearby + Similar (app/nearby.py; owner, 2026-10-29; BETA) ---------------------------------

def _miles(v, default=None):
    n = _int(v)
    return n if n in nearby.MILES else default


@app.get("/org/{ein}/nearby-similar", response_class=HTMLResponse)
def org_nearby_similar(request: Request, ein: str, miles: str = "", near: str = ""):
    """The panel on the org page (a fragment, loaded after the page)."""
    o = _org_or_404(ein)
    ns = {"rows": [], "terms": [], "center": None}
    if nearby.ready():
        try:
            ns = nearby.similar(o["ein"], _miles(miles), near.strip()[:100] or None)
        except Exception:  # noqa: BLE001 - an extra section; never fail
            log.exception("nearby similar for %s", o["ein"])
            ns = {"rows": [], "terms": [], "center": None, "error": "failed"}
    return render(request, "_nearby_panel.html", o=o, ns={**ns, "seed_name": o["name"]},
                  miles_choices=nearby.MILES)


@app.get("/nearby", response_class=HTMLResponse)
def nearby_page(request: Request, like: str = "", near: str = "", miles: str = "", as_: str = Query("", alias="as")):
    like, near = like.strip()[:300], near.strip()[:100]
    m = _miles(miles, nearby.DEFAULT_MILES)
    ready = nearby.ready()
    ns, seed, choices = {"rows": [], "terms": [], "center": None}, None, []
    if ready and (like or near):
        if like and as_ != "words":
            dig = re.sub(r"\D", "", like)
            if re.fullmatch(r"\d{2}-?\d{7}", like) and queries.org_exists(dig):
                seed = queries.org_name(dig)
            else:
                org, cands = funders.resolve_org(like)
                if not org and cands:      # several close names: the one named exactly, else let the reader pick
                    same = [c for c in cands if c.get("name_norm") == normalize_org(like)]
                    org = same[0] if len(same) == 1 else None
                    choices = [c for c in cands if not org or c["ein"] != org["ein"]][:8]
                seed = queries.org_name(org["ein"]) if org and org.get("ein") else None
        if seed:
            ns = nearby.similar(seed["ein"], m if near else None, near or None, limit=nearby.MAX)
            ns = {**ns, "seed_name": seed["name"]}
        elif like:
            ns = nearby.like_text(like, m if near else None, near or None)
        else:
            ns = nearby.nearby(near, m)
    return render(request, "nearby.html", like=like, near=near, miles=m, ready=ready, ns=ns, seed=seed, choices=choices,
                  like_label=(seed or {}).get("name") or like, miles_choices=nearby.MILES)


# --- Nonprofit Dreamer (app/dreamer.py; owner, 2026-10-30; BETA) -------------------------------

@app.get("/dreamer", response_class=HTMLResponse)
def dreamer_page(request: Request, q: str = "", kind: str = "", where: str = "", pay: str = "", sense: str = ""):
    q, where, sense = " ".join(q.split())[:200], where.strip()[:100], sense.strip()[:40]
    kind = kind.upper() if kind.upper() in dreamer.NTEE else ""
    ready = dreamer.ready()
    d = None
    if ready and (q or kind):
        try:
            d = dreamer.dream(kind, q, where, pay == "1", sense)
        except Exception:  # noqa: BLE001 - a slow or odd description: say so, never a 500
            log.exception("dreamer %r %r %r", q, kind, where)
            ready = False
    return render(request, "dreamer.html", d=d, where=where, ready=ready, dr=dreamer)


@app.get("/topics", response_class=HTMLResponse)
def topics_page(request: Request, q: str = "", state: str = "", ntee: str = "", area: str = ""):
    q = q.strip()[:200]
    st = state.upper() if _STATE.match(state or "") else None
    code = ntee.upper()[:3] if re.fullmatch(r"[A-Za-z][0-9A-Za-z]{0,2}", ntee or "") else None
    ready = funders_ready()
    # One area (owner, 2026-11-13): ?area=<gisjoin> from an area page's topic section lists the matches there only.
    ar = census_mod.area(area.strip()) if re.fullmatch(r"G\d{3,14}", area.strip() or "") and census_mod.ready() else None
    if ready and q and ar:
        t = census_mod.topic_in_area(ar, q, code)
        names = {r["ein"]: r["name"] for r in t["rows"]}
        tf = {"topic": t, "rows": funders.funders_of_set(list(names), names)} if names else None
    else:
        tf = funders.topic_funders(q, st, code) if ready and q else None
        t = tf["topic"] if tf else {"words": funders.topic_words(q), "rows": [], "codes": [], "total": 0}
    if t.get("rows"):
        census_mod.county_links(t)      # each organization's county, the link carrying the topic (owner, 2026-11-13)
    return render(request, "topics.html", q=q, ready=ready, t=t, tf=tf["rows"] if tf else None)


@ttl_lru(ttl=900)
def _coverage_years() -> str:
    try:
        c = queries.coverage()
        return f"{c['first']} to {c['last']}" if c and c.get("first") else ""
    except Exception:  # noqa: BLE001
        return ""


@app.get("/org/{ein}/grants/{year}.csv")
def org_grants_csv(ein: str, year: int):
    ein, rows = _grants_year_or_404(ein, year)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=GRANT_CSV_FIELDS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({**r, "filing_url": f"{SITE_URL}/filing/{r['fid']}"})
    return Response(buf.getvalue() + csvfoot.footer(f"/org/{ein}/grants/{year}"), media_type="text/csv; charset=utf-8",
                    headers=csvfoot.disposition(f"org-{ein}-grants-{year}"))


@app.get("/org/{ein}/grants/{year}", response_class=HTMLResponse)
def org_grants_year(request: Request, ein: str, year: int, fragment: int = 0):
    """One tax year's grants: an HTML fragment when an org page opens that year, else a full page."""
    ein, rows = _grants_year_or_404(ein, year)
    org = queries.org_name(ein)
    resp = render(request, "_grants_year.html" if fragment else "grants_year.html", ein=ein, year=year, rows=rows,
                  org=org)
    if fragment:
        resp.headers["Link"] = f'<{SITE_URL}/org/{ein}/grants/{year}>; rel="canonical"'
    return resp


@app.get("/contractor/{key}", response_class=HTMLResponse)
def contractor_page(request: Request, key: str):
    from app import slugs
    cid = slugs.parse("contractor", key)
    data = queries.contractor(int(cid)) if cid else None
    if not data:
        raise HTTPException(404)
    # Every record of a vendor name has one page: the canonical record's (merged duplicates).
    moved = slugs.redirect(request, "contractor", data["canonical_id"], data["contractor"]["name_raw"])
    if moved:
        return moved
    c = data["contractor"]
    terms = " ".join(x for x in (c["name_raw"], c["city"], c["state"]) if x)
    from app import seo
    meta = seo.contractor(data, slugs.canonical("contractor", data["canonical_id"], c["name_raw"]))
    return render(request, "contractor.html", find_url="https://duckduckgo.com/?q=" + quote(terms), seo=meta, **data)


def _usd(n) -> str | None:
    try:
        return money(float(n)) if n is not None else None
    except (TypeError, ValueError):
        return None


def filing_summary(f: dict) -> str:
    """What this filing shows, in a paragraph built from its own fields (the lead of the page, its meta description)."""
    name = f.get("name") or f.get("org_name") or f["ein"]
    where = ", ".join(x for x in ((f.get("city") or "").title(), f.get("state") or "") if x)
    s = f"{name}{' (' + where + ')' if where else ''} filed IRS Form {f['form_type']} for tax year {f.get('tax_year') or 'unknown'}"
    if f.get("tax_period_begin") and f.get("tax_period_end"):
        s += f", covering {f['tax_period_begin']} to {f['tax_period_end']}"
    if f.get("filed_date"):
        s += f"; the IRS received it on {f['filed_date']}"
    s += "."
    facts = [(label, _usd(f.get(k))) for label, k in (("total revenue", "total_revenue"), ("total expenses", "total_expenses"),
             ("contributions and grants", "contributions"), ("total assets at year end", "total_assets_eoy"), ("net assets at year end", "net_assets_eoy"))]
    facts = [f"{label} of {v}" for label, v in facts if v]
    if facts:
        s += " It reported " + (", ".join(facts[:-1]) + (", and " if len(facts) > 2 else " and ") + facts[-1] if len(facts) > 1 else facts[0]) + "."
    if f.get("num_employees") not in (None, "", 0, "0"):
        s += f" It had {int(f['num_employees']):,} employees."
    if f.get("mission"):
        s += " Its stated mission: " + str(f["mission"]).strip().rstrip(".").capitalize() + "."
    return s


def filing_jsonld(f: dict, summary: str, source_url: str) -> dict:
    from app import slugs
    name = f.get("name") or f.get("org_name") or f["ein"]
    ld = {"@context": "https://schema.org", "@type": "Dataset", "name": f"{name}: Form {f['form_type']}, tax year {f.get('tax_year') or 'unknown'}",
          "description": summary, "url": f"{SITE_URL}/filing/{f['id']}", "identifier": f.get("object_id"),
          "license": SITE_URL + "/data#license", "isAccessibleForFree": True, "isBasedOn": source_url,
          "creator": {"@type": "Organization", "name": "Internal Revenue Service"},
          "publisher": {"@id": SITE_URL + "/#organization"},
          "about": {"@type": "NGO", "name": name, "taxID": f["ein"], "url": SITE_URL + slugs.canonical("org", f["ein"], name)}}
    if f.get("tax_period_begin") and f.get("tax_period_end"):
        ld["temporalCoverage"] = f"{f['tax_period_begin']}/{f['tax_period_end']}"
    if f.get("filed_date"):
        ld["datePublished"] = str(f["filed_date"])
    return ld


@app.get("/filing/{fid}", response_class=HTMLResponse)
def filing_page(request: Request, fid: int):
    f = queries.filing(fid)
    if not f:
        raise HTTPException(404)
    try:
        sections = filing_view.render(filing_view.load_xml(f["xml_path"]))
    except FileNotFoundError:
        sections = None
    pp = propublica_filing(f["ein"], f["object_id"])
    summary = filing_summary(f)
    extra = ", ".join(x for x in (f"{_usd(f.get('total_revenue'))} revenue" if _usd(f.get("total_revenue")) else "",
                                  f"{_usd(f.get('total_expenses'))} expenses" if _usd(f.get("total_expenses")) else "") if x)
    return render(request, "filing.html", f=f, sections=sections, propublica_url=pp, summary=summary, title_extra=extra,
                  seo={"description": summary, "jsonld": filing_jsonld(f, summary, pp)})


@app.get("/filing/{fid}/xml")
def filing_xml(fid: int):
    f = queries.filing(fid)
    if not f:
        raise HTTPException(404)
    try:
        xml = filing_view.load_xml(f["xml_path"])
    except FileNotFoundError:
        raise HTTPException(404)
    return Response(xml, media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="{f["object_id"]}_public.xml"'})


# --- JSON API -----------------------------------------------------------------

def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def usage_stats(request: Request, call_next):
    """Usage stats for the daily report, production only (app/analytics.py)."""
    return await analytics.middleware(request, call_next)


@app.middleware("http")
async def no_trailing_slash(request: Request, call_next):
    """/org/x/ is /org/x: a permanent (301) redirect, so each page has one URL (Starlette's own is a 307)."""
    path = request.url.path
    if request.url.path != "/mcp/" and (request.method in ("GET", "HEAD") and len(path) > 1 and path.endswith("/") and not path.startswith("/static/")):
        q = request.url.query
        return RedirectResponse(path.rstrip("/") + (f"?{q}" if q else ""), status_code=301)
    return await call_next(request)


@app.post("/e", include_in_schema=False)
async def usage_beacon(request: Request):
    """Client-side actions for the usage stats (Copy table). Anything not on the list is ignored."""
    name = (await request.body())[:40].decode("ascii", "ignore").strip()
    if name in analytics.BEACON_EVENTS:
        analytics.event(request, name)
    return Response(status_code=204)


@app.middleware("http")
async def api_rate_limit(request: Request, call_next):
    if (request.url.path.startswith("/api/") and not request.url.path.startswith("/api/docs")
            and request.url.path != "/api/openapi.json"):
        if not limiter.allow(_client_ip(request)):
            return JSONResponse({"error": "rate limited; this is an extreme-volume ceiling, please slow down (contact info@furp.org if this is a mistake)"},
                                status_code=429, headers={"Retry-After": "5"})
    return await call_next(request)


def _jsonable(v):
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if type(v).__name__ == "Decimal":
        return float(v)
    return v


@app.get("/api/search")
def api_search(request: Request, q: str = "", type: str = "name", page: int = Query(1, ge=1)):
    q, page = q.strip()[:MAX_QUERY], min(page, MAX_PAGE)
    if type in ("firm", "daf"):
        place = place_filters(request)
        return _jsonable({"q": q, "type": type, "page": page, "per_page": queries.FIRM_PAGE, **place,
                          **cached_firms(q, page, daf_only=type == "daf", **place)})
    people, institutions, contractors, orgs, _schools = run_searches(q, search_filters(request), page)
    for r in people["results"]:
        r["match"] = BAND_NAMES.get(r.get("band"), "other")
    return _jsonable({"q": q, "page": page, "per_page": queries.PAGE, **people, "institutions": institutions,
                      "contractors": contractors, "organizations": orgs})


@app.get("/api/person/{cluster_id}")
def api_person(cluster_id: int):
    from app import suppress
    if suppress.is_suppressed_person(cluster_id):
        return suppress.gone()
    data = cached_person(cluster_id)
    data = dict(data) if data else data
    if not data:
        moved = queries.resolve_person(cluster_id)
        if moved and moved != cluster_id:
            return RedirectResponse(f"/api/person/{moved}", status_code=301)
        raise HTTPException(404)
    data.pop("org_names", None)
    return _jsonable(data)


@app.get("/api/org/{ein}")
def api_org(ein: str):
    data = cached_org(re.sub(r"\D", "", ein).zfill(9))
    if not data:
        raise HTTPException(404)
    return _jsonable(data)


@app.get("/api/boards")
def api_boards():
    meta = boards.meta()
    return _jsonable({"boards": [{
        "slug": b.slug, "title": b.title, "subtitle": b.subtitle, "definition": b.definition,
        "formula": b.formula, "notes": b.notes, "coverage_window": boards.window(meta.get(b.slug)),
        "rows": (meta.get(b.slug) or {}).get("n_rows"), "refreshed_at": (meta.get(b.slug) or {}).get("refreshed_at"),
        "url": f"{SITE_URL}/boards/{b.slug}", "csv": f"{SITE_URL}/boards/{b.slug}.csv"} for b in boards.visible()],
        "note": boards.STANDING_LINE})


@app.get("/api/boards/{slug}")
def api_board(request: Request, slug: str, page: int = Query(1, ge=1)):
    board, page = _board_or_404(slug), min(page, MAX_BOARD_PAGE)
    meta = boards.meta().get(board.slug)
    window = boards.window(meta)
    filters = board_filters(request)
    try:
        data = boards.page(board, filters, page) if meta else {"rows": [], "total": 0}
    except psycopg.errors.UndefinedTable:      # registered but its table is not built yet: an empty board, never a 500
        meta, data = None, {"rows": [], "total": 0}
    fields = boards.csv_fields(board, _board_spec(board, filters))
    return _jsonable({"slug": board.slug, "title": board.title, "subtitle": board.subtitle,
                      "definition": board.definition, "formula": board.formula, "notes": board.notes,
                      "note": boards.STANDING_LINE, "coverage_window": window, "page": page,
                      "per_page": board.per_page, "total": data["total"],
                      "value": {"key": "value", "label": board.value.label}, "columns": fields,
                      "rows": [_row_out(board, r, window, fields) for r in data["rows"]]})


# --- errors -------------------------------------------------------------------

@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    if exc.status_code == 404:
        return render(request, "404.html", status_code=404)
    return render(request, "500.html", status_code=exc.status_code)


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    import psycopg
    if isinstance(exc, (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable)) or \
            type(exc).__name__ in ("PoolTimeout", "TooManyRequests"):
        # A query hit the statement timeout (or the pool was full): a brief "try again", not a server error.
        log.warning("busy: %s on %s", type(exc).__name__, request.url.path)
        headers = {"Retry-After": "10", "Cache-Control": "no-store"}
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "busy, try again in a few seconds"}, status_code=503, headers=headers)
        resp = render(request, "busy.html", status_code=503)
        resp.headers.update(headers)
        return resp
    log.exception("unhandled error on %s", request.url.path)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "server error"}, status_code=500)
    return render(request, "500.html", status_code=500)


from app import schools_hub  # noqa: E402

# === BEGIN student-loans block (student loan ABS pages: app/student_loans.py) ===
from app import student_loans  # noqa: E402

app.include_router(student_loans.router)
templates.env.globals["sl_last_update"] = student_loans.last_update   # coverage notice: last updated
from app import tuition  # noqa: E402
templates.env.globals.update(tuition_summary=tuition.summary, tuition_dollars=tuition.dollars)   # templates/_tuition.html
# === END student-loans block ===

# === BEGIN politics block (FEC campaign contributions: app/politics.py) ===
from app import politics  # noqa: E402

app.include_router(politics.router)
templates.env.globals["politics_public"] = politics.PUBLIC
# === END politics block ===

# === BEGIN get-ideas block (morning email for reporters: app/reporters.py) ===
from app import reporters  # noqa: E402

app.include_router(reporters.router)
# === END get-ideas block ===

# === BEGIN who block (people everywhere: app/who.py, loader/people_index.py) ===
from app import who  # noqa: E402

app.include_router(who.router)
from app import openrouter_admin  # noqa: E402
app.include_router(openrouter_admin.router)
from app import sitemapserve  # noqa: E402
app.include_router(sitemapserve.router)
# === END who block ===

# === BEGIN fedspend block (USAspending federal awards: app/fedspend.py) ===
from app import fedspend  # noqa: E402

app.include_router(fedspend.router)
templates.env.globals["fedspend_public"] = fedspend.PUBLIC
# === BEGIN foia block (public-records request creator: app/foia.py) ===
from app import foia  # noqa: E402
app.include_router(foia.router)
templates.env.globals["foia_public"] = foia.public
# === END foia block ===
# === BEGIN s1profile block (S-1 strategic profile: app/s1profile.py) ===
from app import s1profile  # noqa: E402
app.include_router(s1profile.router)
# === END s1profile block ===
# === END fedspend block ===

# === BEGIN corporate block (SEC insiders, Form D, CEO pay: app/corporate.py) ===
from app import corporate  # noqa: E402

app.include_router(corporate.router)
templates.env.globals["sec_public"] = corporate.PUBLIC
from app import adv  # noqa: E402  (Form ADV fund pages and person sections: app/adv.py)

app.include_router(adv.router)
# === Accounts and Deep Queries (app/accounts.py, app/deep.py; owner, 2026-10-29) ===
from app import accounts as _accounts, deep as _deep  # noqa: E402
app.include_router(_accounts.router)
# The FURP space: magic-link login for named people, private folders in Azure, an admin page (app/space.py; owner, 2026-11-11)
from app import space as _space  # noqa: E402
app.include_router(_space.router)
templates.env.globals["space_bar"] = _space.bar       # the logged-in line at the top of every page (base.html)
app.include_router(_deep.router)
from app import space_docs as _space_docs  # noqa: E402
app.include_router(_space_docs.router)         # public documents from the FURP space: /docs, /docs/<token> (owner, 2026-11-12)
templates.env.globals["adv"] = adv
templates.env.globals["nearby_miles"] = nearby.MILES
from app import buybacks as bbmod  # noqa: E402  (share buybacks and insider trades: app/buybacks.py)

templates.env.globals["bbmod"] = bbmod
from app import formd_parties as fparty  # noqa: E402  (Form D related persons as people and organizations)

app.include_router(fparty.router)
templates.env.globals["fparty"] = fparty
from app import registrations as regmod  # noqa: E402  (securities registration: app/registrations.py)

templates.env.globals["regmod"] = regmod
from app import business  # noqa: E402  (state business registries: app/business.py)

app.include_router(business.router)
from app import segments as _segments  # noqa: E402

app.include_router(_segments.router)        # segments from VSTRAT (docs/vstrat-segments.md; owner, 2026-11-06)
from app import top  # noqa: E402  (the /top hub of priority pages: app/top.py)

app.include_router(top.router)
templates.env.globals["biz"] = business
from app import pensions as pmod  # noqa: E402  (public pension investors: app/pensions.py)

templates.env.globals["pmod"] = pmod
from app import comments as cmod  # noqa: E402  (anonymous comments: app/comments.py)

app.include_router(cmod.router)
templates.env.globals["cmod"] = cmod
# === END corporate block ===

# === BEGIN lobbying block (federal lobbying: app/lobbying.py) ===
from app import lobbying  # noqa: E402

app.include_router(lobbying.router)
templates.env.globals["lda_public"] = lobbying.PUBLIC
from app import fara as fara_mod  # noqa: E402  (foreign agents, FARA: app/fara.py)
app.include_router(fara_mod.router)
templates.env.globals["fara"] = fara_mod                   # _person_fara.html, _org_fara.html
templates.env.globals["fara_public"] = fara_mod.PUBLIC
from app import ipos as ipos_mod  # noqa: E402  (IPO registrations, S-1 and F-1: app/ipos.py; owner, 2026-11-12)
app.include_router(ipos_mod.router)                       # /ipos, /ipos/filings, /ipos/companies, /ipos/by/..., /ipos/<cik>
from app import districts as districts_mod  # noqa: E402  (US school districts: app/districts.py, loader/k12.py)
app.include_router(districts_mod.router)                   # /districts, /districts/<state>, /district/<leaid>
from app import property as property_mod  # noqa: E402  (property records and LLC unmasking: app/property.py)
from app import sellers as sellers_mod  # noqa: E402  (selling stockholders in SEC resale filings: app/sellers.py)
from app import maib as maib_mod  # noqa: E402  (UK marine accidents, MAIB open data: app/maib.py)
from app import gleif as gleif_mod  # noqa: E402  (GLEIF legal entity identifiers and parents: app/gleif.py)
from app import de_reg as de_reg_mod  # noqa: E402  (German companies and officers: app/de_reg.py)
app.include_router(de_reg_mod.router)                     # /de, /de/search, /de/company/<n>, /de/person
app.include_router(gleif_mod.router)                      # /gleif, /gleif/search, /gleif/lei/<lei>
from app import energy as energy_mod  # noqa: E402  (FERC and state utility commission dockets: app/energy.py)
app.include_router(energy_mod.router)                     # /energy, /energy/docket/<n>, /energy/party/<n>, /energy/puc
from app import fdic as fdic_mod  # noqa: E402  (FDIC-insured banks: app/fdic.py)
app.include_router(fdic_mod.router)                       # /banks, /banks/<cert>, /banks/failures
from app import cms as cms_mod  # noqa: E402  (CMS Care Compare: app/cms.py)
app.include_router(cms_mod.router)                        # /care, /care/nursing-homes/<ccn>, /care/hospitals/<ccn>, /care/company/<key>
from app import fdadevice as fdv_mod  # noqa: E402  (FDA medical devices: app/fdadevice.py)
app.include_router(fdv_mod.router)                        # /devices, /devices/clearance/<k>, /devices/recall/<n>, /devices/company/<key>, /devices/code/<c>
from app import tariffs as tariffs_mod  # noqa: E402  (tariffs: app/tariffs.py)
app.include_router(tariffs_mod.router)                    # /tariffs, /tariffs/code/<n>, /tariffs/company/<key>, ...
from app import orangebook as ob_mod  # noqa: E402  (FDA Orange Book: app/orangebook.py)
app.include_router(ob_mod.router)                         # /orangebook, /orangebook/application/<key>, /orangebook/patent/<n>, /orangebook/company/<key>
from app import clinicaltrials as ctr_mod  # noqa: E402  (ClinicalTrials.gov: app/clinicaltrials.py)
app.include_router(ctr_mod.router)                        # /trials, /trials/study/<nct>, /trials/sponsor/<key>, /trials/condition/<key>
from app import nhtsa as nhtsa_mod  # noqa: E402  (NHTSA vehicle safety: app/nhtsa.py)
app.include_router(nhtsa_mod.router)                      # /nhtsa, /nhtsa/recall/<n>, /nhtsa/investigation/<n>, /nhtsa/manufacturer/<key>, /nhtsa/model/<make>/<model>
from app import ucmr as ucmr_mod  # noqa: E402  (EPA UCMR drinking water testing: app/ucmr.py)
app.include_router(ucmr_mod.router)                       # /water, /water/system/<pwsid>
from app import alaska as alaska_mod  # noqa: E402  (Alaska business and professional licenses: app/alaska.py)
app.include_router(alaska_mod.router)                     # /alaska-licenses, /alaska-licenses/<kind>/<number>
templates.env.globals["ak"] = alaska_mod
from app import regs as regs_mod  # noqa: E402  (federal rulemaking dockets and commenters: app/regs.py)
app.include_router(regs_mod.router)                       # /regulations, /regulations/docket/<id>, /regulations/commenter/<name>
from app import spectrum as spectrum_mod  # noqa: E402  (FCC radio licenses: app/spectrum.py)
app.include_router(spectrum_mod.router)                   # /spectrum, /spectrum/license/<usi>, /spectrum/licensee/<key>
from app import sbir as sbir_mod  # noqa: E402  (SBIR and STTR awards: app/sbir.py)
app.include_router(sbir_mod.router)                       # /sbir, /sbir/firm/<key>, /sbir/award/<id>
from app import sam as sam_mod  # noqa: E402  (SAM.gov entity registrations: app/sam.py)
app.include_router(sam_mod.router)                        # /federal-contractors, /federal-contractors/<uei>
from app import usasub as usasub_mod  # noqa: E402  (USAspending subawards: app/usasub.py)
app.include_router(usasub_mod.router)                     # /federal-spending/subawards, /federal-spending/subawards/recipient/<key>, /federal-spending/subawards/prime/<key>
from app import epa as epa_mod  # noqa: E402  (EPA environmental enforcement, ECHO: app/epa.py)
app.include_router(epa_mod.router)                        # /epa, /epa/search, /epa/facility/<id>, /epa/case/<id>, /epa/company/<name>
from app import press as press_mod  # noqa: E402  (press-release repository: app/press.py, loader/press.py)
app.include_router(press_mod.router)
from app import police as police_mod  # noqa: E402  (police press releases: app/police.py)
app.include_router(police_mod.router)
app.include_router(_thewire.router)                      # /the-wire
app.include_router(sellers_mod.router)                    # /sellers, /sellers/issuer/<cik>, /sellers/holder?key=
app.include_router(property_mod.router)                   # /property, /property/buyers, /property/networks, /property/llc/<name>
app.include_router(maib_mod.router)                       # /maib, /maib/occurrences, /maib/occurrence/<id>
from app import s1_xref as s1_xref_mod  # noqa: E402  (people and holders named in S-1s: app/s1_xref.py)
app.include_router(s1_xref_mod.router)                    # /ipos/person/<pid>, /ipos/holder/<key>
templates.env.globals["ipos"] = ipos_mod                   # paths, form labels, the IPO marker on insider tables
templates.env.globals["ipos_public"] = ipos_mod.PUBLIC
from app import form5500 as f5_mod, openpayments as op_mod, pay as pay_mod, xlinks as xl_mod  # noqa: E402  (owner, 2026-11-04)
app.include_router(f5_mod.router)                         # Form 5500 plan sponsors: /form5500
app.include_router(op_mod.router)                         # CMS Open Payments: /openpayments
app.include_router(pay_mod.router)                        # state and city payroll: /pay
from app import ex21 as ex21_mod  # noqa: E402  (SEC Exhibit 21 subsidiaries: app/ex21.py)
templates.env.globals.update(f5=f5_mod, op=op_mod, pay=pay_mod, xl=xl_mod, ex21=ex21_mod)   # sections and cross-links on existing pages
from app import wikipedia as wp_mod  # noqa: E402  (owner, 2026-11-14: "About (Wikipedia)" blocks, loader/wikipedia.py)
templates.env.globals["wp"] = wp_mod
templates.env.globals["pay_public"] = pay_mod.PUBLIC and f5_mod.PUBLIC
templates.env.globals["fdic_public"] = fdic_mod.PUBLIC
templates.env.globals["cms_public"] = cms_mod.PUBLIC
templates.env.globals["fdadevice_public"] = fdv_mod.PUBLIC
templates.env.globals["orangebook_public"] = ob_mod.PUBLIC
templates.env.globals["trials_public"] = ctr_mod.PUBLIC
templates.env.globals["ucmr_public"] = ucmr_mod.PUBLIC
templates.env.globals["fcc_public"] = spectrum_mod.PUBLIC
templates.env.globals["nhtsa_public"] = nhtsa_mod.PUBLIC
templates.env.globals["ob_for_patent"] = ob_mod.for_patent
templates.env.globals["openpayments_public"] = op_mod.PUBLIC
from app import categories as cats_mod  # noqa: E402  (owner, 2026-11-05: NTEE codes and FURP topics)
app.include_router(cats_mod.router)                       # /categories, the tree, the lists and the describe-it lookup
templates.env.globals.update(cats=cats_mod)               # the NTEE and FURP lines on organization pages
templates.env.globals["categories_public"] = cats_mod.PUBLIC
from app import census as census_mod  # noqa: E402

app.include_router(census_mod.router)                     # /census: the census (IPUMS NHGIS) against every record with a place (owner, 2026-11-12)
templates.env.globals["census"] = census_mod                # "The area" sections on entity pages (templates/_census_area_section.html)
templates.env.globals["census_public"] = census_mod.PUBLIC
from app import fred as fred_mod  # noqa: E402
templates.env.globals["fred"] = fred_mod                    # "Economy now (FRED)" blocks and real_dollars (templates/_fred_block.html; owner, 2026-11-13)
# === BEGIN uk-charities block (UK charity register: app/uk_charities.py, loader/uk_charities.py; owner, 2026-11-14) ===
from app import uk_charities as uk_mod  # noqa: E402

app.include_router(uk_mod.router)                           # /uk, /uk/search, /uk/charity/<number>, /uk/trustee/<id>
templates.env.globals["ukc"] = uk_mod                       # "Also in the UK" on organization and person pages, search results
from app import gdelt_news as news_mod  # noqa: E402
app.include_router(news_mod.router)                         # /news-index (GDELT news; owner, 2026-11-14)
templates.env.globals["gnews"] = news_mod                   # "In the news" blocks (templates/_news_block.html)
# === END uk-charities block ===
# === BEGIN uk-companies block (Companies House: app/uk_companies.py, loader/uk_companies.py; owner, 2026-11-14) ===
from app import uk_companies as ukco_mod  # noqa: E402

app.include_router(ukco_mod.router)                          # /uk/companies, /uk/companies/search, /uk/company/<number>
templates.env.globals["ukco"] = ukco_mod
# === END uk-companies block ===
# === END lobbying block ===

# Helpers the data sections on person and organization pages use (they are included outside their own routes).
templates.env.globals.update(pol=politics, fs=fedspend, sec=corporate, lob=lobbying)
NL_FIELDS.update({"firm", "classification", "reason"})     # the food_recalls question (app/ask.py)
NL_FIELDS.update({"company"})                               # the buybacks question (app/ask.py, app/buybacks.py)
NL_FIELDS.update({"place", "measure", "children", "lowest_first"})   # the census_area question (app/census.py; 2026-11-13)

# === BEGIN explain block ("Explain what I'm seeing": app/explain.py) ===
from app import explain as page_explain  # noqa: E402

templates.env.globals["explain_prefixes"] = page_explain.PREFIXES


@app.get("/explain", response_class=HTMLResponse, include_in_schema=False)
def explain_page(request: Request, u: str = ""):
    """A plain-English explanation of one page's data (HTML fragment for static/site.js), on click only."""
    if not u.startswith("/") or u.startswith("//") or len(u) > 1500 or not u.startswith(page_explain.PREFIXES):
        return HTMLResponse("", status_code=400)
    # Owner, 2026-10-21: 3 explanations a day per visitor (a plain cookie, "day:count"), then a pointer to Support.
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
    day, _, n = (request.cookies.get(EXPLAIN_COOKIE) or "").partition(":")
    used = int(n) if day == today and n.isdigit() else 0
    if used >= EXPLAIN_PER_DAY:
        return HTMLResponse(EXPLAIN_LIMIT_HTML, headers={"Cache-Control": "no-store"})
    if not page_explain.cached_only(u) and not page_explain.LIMIT.allow(_client_ip(request)):
        return HTMLResponse("", status_code=429)
    try:
        out = page_explain.explain(u)
    except Exception:  # noqa: BLE001 - an explanation never breaks anything
        log.exception("explain: %s", u)
        out = ""
    resp = HTMLResponse(out, headers={"Cache-Control": "no-store"})
    resp.set_cookie(EXPLAIN_COOKIE, f"{today}:{used + 1}", max_age=2 * 86400, httponly=True, secure=True,
                    samesite="lax")
    return resp


@app.post("/explain/auto", include_in_schema=False)
async def explain_auto(request: Request, u: str = ""):
    """An entity page's explanation for a person's browser (app/autoexplain.py): cached, or generated once, within
    the rate limits and the daily cap. JSON {status, html}."""
    from app import autoexplain
    if not u.startswith("/") or u.startswith("//") or len(u) > 500 or not autoexplain.is_entity(u):
        return JSONResponse({"status": "blocked", "html": ""}, status_code=400)
    try:
        out = autoexplain.generate(request, u)
    except Exception:  # noqa: BLE001 - an explanation never breaks anything
        log.exception("explain/auto: %s", u)
        out = {"status": "none", "html": ""}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.post("/explain/more", include_in_schema=False)
async def explain_more(request: Request, u: str = ""):
    """"Explain more" on an entity page: the deeper Opus explanation, by POST only (a crawler following links never
    triggers it), cached for everyone after (app/autoexplain.py, tier "deep")."""
    from starlette.concurrency import run_in_threadpool
    from app import autoexplain
    if not u.startswith("/") or u.startswith("//") or len(u) > 500 or not autoexplain.is_entity(u):
        return JSONResponse({"status": "blocked", "html": ""}, status_code=400)
    try:
        out = await run_in_threadpool(autoexplain.generate, request, u, "deep")
    except Exception:  # noqa: BLE001
        log.exception("explain/more: %s", u)
        out = {"status": "none", "html": ""}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/explain/resume", response_class=HTMLResponse, include_in_schema=False)
def explain_resume(request: Request, t: str = ""):
    """The owner's one-click link from the cap email: turns generation back on (once per token)."""
    from app import autoexplain
    with db.conn() as conn:
        ok = bool(t) and autoexplain.resume(conn, t, by="link")
    body = ("<p>Explanations are generating again. Today's spend keeps counting against the cap.</p>" if ok
            else "<p>That link is not valid or was already used. Run <code>python -m app.autoexplain resume</code> on the server instead.</p>")
    return render(request, "message.html", title="Explanations" + (" resumed" if ok else ""), body=body) \
        if TEMPLATE_EXISTS("message.html") else HTMLResponse(body, status_code=200 if ok else 400)


def TEMPLATE_EXISTS(name: str) -> bool:
    try:
        templates.env.get_template(name)
        return True
    except Exception:  # noqa: BLE001
        return False


EXPLAIN_COOKIE = "furp_explain"
EXPLAIN_PER_DAY = 3
EXPLAIN_LIMIT_HTML = ("<p>That's today's 3 free explanations. Each one is written by an AI model that costs us money "
                      "to run. <a href=\"/support\">Support FURP</a> to help keep them coming; you get 3 more "
                      "tomorrow.</p>")
# === END explain block ===

# === BEGIN news block (FURP in the News: app/news.py, content/in-the-news.yml) ===
from app import news as furp_news  # noqa: E402

templates.env.globals["furp_news"] = furp_news.articles


@app.get("/about/news", response_class=HTMLResponse)
def news_page(request: Request):
    return render(request, "about_news.html", news_items=furp_news.articles())
# === END news block ===

# === BEGIN sections block (order of the record sections on person and org pages: app/sections.py) ===
from app import sections as page_sections  # noqa: E402

templates.env.globals["sections"] = page_sections


@app.get("/about/form-d", response_class=HTMLResponse)
def about_form_d(request: Request):
    return render(request, "about_form_d.html")
# === END sections block ===

# === BEGIN recalls block (food recalls: app/recalls.py) ===
from app import recalls as food_recalls  # noqa: E402

app.include_router(food_recalls.router)
templates.env.globals["rc"] = food_recalls            # _recalls_section.html on org, company, client, recipient pages
templates.env.globals["recalls_public"] = food_recalls.PUBLIC
# === END recalls block ===

# === BEGIN map block (map-ready CSV and GeoJSON: app/geo.py) ===
from app import geo as map_geo  # noqa: E402

MAP_KINDS = ("orgs", "daf_orgs", "top_paid", "vendors", "board", "recalls", "payroll", "coaches")
templates.env.globals["map_kinds"] = MAP_KINDS
templates.env.globals["map_ready"] = map_geo.ready
from app import irs_info  # noqa: E402

templates.env.globals["irs_info"] = irs_info          # exempt status on organization pages (loader/irs_status.py)


def _map_format(request: Request) -> str:
    return "geojson" if request.query_params.get("format") == "geojson" else "csv"


@app.get("/boards/{slug}/map", include_in_schema=False)
def board_map(request: Request, slug: str):
    """A leaderboard (with its filters) as map-ready CSV or GeoJSON: rows placed at their organization's ZIP."""
    board = _board_or_404(slug)
    window = boards.window(boards.meta().get(board.slug))
    filters = board_filters(request)
    page_fields = boards.csv_fields(board, _board_spec(board, filters))    # the same order as the on-screen table
    raw = boards.all_rows(board, filters, limit=CSV_MAX_ROWS) if boards.meta().get(board.slug) else []
    rows = [{**_row_out(board, r, window, page_fields), "subject_key": r.get("subject_key")} for r in raw]
    located = map_geo.locate(rows)
    fields = map_geo.fields_for(located, page_fields)
    return map_geo.response(located, [f for f in fields if f != "subject_key"], _map_format(request), board.slug,
                            f"/boards/{board.slug}")


@app.get("/ask/map", include_in_schema=False)
def ask_map(request: Request):
    """A plain-text search's results (its structured form, as in the Edit link) as map-ready CSV or GeoJSON."""
    parsed = _intent_from_form(request.query_params)
    if parsed.get("intent") in (None, "unknown", "plain"):
        raise HTTPException(404)
    res = ask.run({**parsed, "limit": ask.MAX_LIMIT})
    rows = res.get("rows") if isinstance(res.get("rows"), list) and res.get("kind") in MAP_KINDS else []
    rows = [dict(r) for r in rows]
    for r in rows:
        if res.get("kind") == "vendors" and r.get("vendor_key"):
            r.setdefault("subject_kind", "vendor")
            r.setdefault("subject_key", r["vendor_key"])
    located = map_geo.locate(rows, individuals=res.get("kind") == "people")
    return map_geo.response(located, map_geo.fields_for(located), _map_format(request),
                            parsed.get("intent", "search"), "/ask")


@app.get("/search/map", include_in_schema=False)
def search_map(request: Request, q: str = "", table: str = "orgs"):
    """The organizations or contractors table of a name search as map-ready CSV or GeoJSON."""
    q = q.strip()[:MAX_QUERY]
    if not q:
        raise HTTPException(404)
    if table == "contractors":
        rows = [{**r, "subject_kind": "vendor", "subject_key": r.get("vendor_key")}
                for r in queries.search_contractors(q, limit=50)]
    else:
        rows = [dict(r) for r in queries.search_orgs(q, limit=50)]
    located = map_geo.locate(rows)
    return map_geo.response(located, map_geo.fields_for(located, ["name"]), _map_format(request),
                            f"search-{table}-{q}", "/search")
# === END map block ===

# === BEGIN today block (the day's checked suggestions: app/ideas.py) ===
@app.get("/today", response_class=HTMLResponse)
@app.get("/today/{day}", response_class=HTMLResponse)
def today_page(request: Request, day: str | None = None):
    """Every checked suggestion in a day's pool, grouped by theme: /today is the latest, /today/YYYY-MM-DD any day."""
    import datetime as _dt
    from app import ideas as home_ideas
    want = None
    if day is not None:
        try:
            want = _dt.date.fromisoformat(day)
        except ValueError:
            raise HTTPException(404)
    d, items = home_ideas.pool_items(want, limit=home_ideas.DAY_PAGE)
    if not items:
        raise HTTPException(404)
    latest = home_ideas.pools()[0]["day"] if home_ideas.pools() else d
    from app import seo as day_seo
    path = f"/today/{d.isoformat()}"
    return render(request, "today.html", day=d, items=items, groups=home_ideas.group(items), is_latest=(d == latest),
                  page_path=path, seo={"jsonld": day_seo.item_list(f"Finds from public records, {d.isoformat()}",
                                                                   path, items)})


@app.get("/about/daily", response_class=HTMLResponse)
def daily_index(request: Request):
    """About > Daily Interesting Things: an index of the /today/YYYY-MM-DD pages, newest first."""
    from app import ideas as home_ideas
    return render(request, "about_daily.html", pools=home_ideas.pools())


@app.get("/insight/{slug}", response_class=HTMLResponse)
def insight_page(request: Request, slug: str):
    """One home-page insight: the stored result of its query (app/insights.py), every entity linked."""
    from app import insights
    run = insights.get_run(slug)
    if not run or not run["cleared"]:
        raise HTTPException(404)
    heads, body = insights.page_rows(run)
    return render(request, "insight.html", run=run, heads=heads, body=body, page_path=f"/insight/{slug}")
# === END today block ===


@app.get("/chat", response_class=HTMLResponse)
def chat_page(request: Request, clear: str = ""):
    """The running list of this visitor's questions and brief answers (app/chat.py), shown only when asked for."""
    from app import chat
    if clear:
        resp = RedirectResponse("/chat", status_code=302)
        resp.delete_cookie(chat.COOKIE)
        return resp
    resp = render(request, "chat.html", turns=chat.history(request), robots="noindex, nofollow")
    return resp

# === BEGIN linkedin block (daily LinkedIn posts: app/linkedin.py) ===
from app import linkedin as li_posts  # noqa: E402

app.include_router(li_posts.router)

# === BEGIN uspto block (USPTO patents and trademarks: app/patents.py, app/trademarks.py) ===
from app import patents as patmod, trademarks as tmmod  # noqa: E402
from app import roles  # noqa: E402

app.include_router(patmod.router)
app.include_router(tmmod.router)

# The public API (/api/v1), llms.txt, /developers and the MCP server (/mcp) for AI assistants (owner, 2026-10-27).
from app import mcp as mcp_server, public_api  # noqa: E402
from app import donate as donate_monthly, mcp_admin, mcp_oauth  # noqa: E402

app.include_router(roles.router)
app.include_router(public_api.router)
from app import humans as _humans  # noqa: E402  (POST /_m)
app.include_router(_humans.router)
app.include_router(mcp_server.router)
app.include_router(mcp_oauth.router)
app.include_router(mcp_admin.router)
from app import signups  # noqa: E402
app.include_router(signups.router)
app.include_router(donate_monthly.router)
templates.env.globals.update(pat=patmod, tmk=tmmod)
from app import ip_firms as ipfmod  # noqa: E402  (firms derived from USPTO records: app/ip_firms.py)

templates.env.globals["ipf"] = ipfmod
# === END uspto block ===
# === END linkedin block ===


class HeadAsGet:
    """Answer HEAD for every GET route: run the GET, send the same status and headers, drop the body.
    Link checkers, crawlers and filter vendors probe with HEAD; FastAPI routes are GET-only by default (405)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "HEAD":
            return await self.app(scope, receive, send)
        scope = dict(scope, method="GET")

        async def no_body(message):
            if message["type"] == "http.response.body":
                if message.get("more_body"):
                    return  # drop every chunk; send one empty final body
                message = {"type": "http.response.body", "body": b""}
            await send(message)

        await self.app(scope, receive, no_body)


class OldDomain:
    """Requests that arrive for the retired domain (nginx sends only id-style URLs here, the ones that redirect to a slug):
    answer ONE 301 straight to the final furp.org URL, never a chain. The app is asked where furp.org would send the same
    path; if it answers with a redirect, that is the target, otherwise the same path on furp.org."""
    HOSTS = {"strategystudio.org", "www.strategystudio.org"}

    def __init__(self, app): self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        host = next((v.decode("latin-1").split(":")[0].lower() for k, v in scope["headers"] if k == b"host"), "")
        if host not in self.HOSTS or scope["path"] == "/stripe/webhook":      # the webhook is registered at the old address; Stripe does not follow redirects
            return await self.app(scope, receive, send)
        path = scope["path"]
        qs = scope.get("query_string", b"").decode("latin-1")
        target = "https://furp.org" + scope.get("raw_path", path.encode()).decode("latin-1").split("?")[0] + ("?" + qs if qs else "")
        inner = dict(scope, scheme="https", headers=[(k, b"furp.org" if k == b"host" else v) for k, v in scope["headers"]])
        seen: dict = {}

        async def grab(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
                seen["loc"] = next((v.decode("latin-1") for k, v in message["headers"] if k == b"location"), None)

        try:
            await self.app(inner, receive, grab)
        except Exception:  # noqa: BLE001 - whatever the app does, the old URL still moves to the same path
            seen = {}
        loc = seen.get("loc")
        if seen.get("status") in (301, 302, 307, 308) and loc:
            if loc.startswith("/"):
                target = "https://furp.org" + loc
            elif loc.startswith(("https://furp.org/", "http://furp.org/")):
                target = "https://furp.org/" + loc.split("furp.org/", 1)[1]
        await send({"type": "http.response.start", "status": 301, "headers": [(b"location", target.encode("latin-1", "ignore")), (b"content-length", b"0"), (b"cache-control", b"public, max-age=86400")]})
        await send({"type": "http.response.body", "body": b""})


_JUNK = dict.fromkeys(map(ord, "\u2060\ufffc\u200b\u200c\u200d\ufeff\u200e\u200f"))


class CleanPath:
    """Invisible characters pasted onto the end of a link (word joiner, object-replacement, zero-width) made a real page a
    404 for crawlers: 301 to the same path without them."""

    def __init__(self, app): self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].translate(_JUNK) != scope["path"]:
            from urllib.parse import quote
            qs = scope.get("query_string", b"").decode("latin-1")
            to = quote(scope["path"].translate(_JUNK), safe="/%:@!$&'()*+,;=-._~") + ("?" + qs if qs else "")
            await send({"type": "http.response.start", "status": 301, "headers": [(b"location", to.encode("latin-1")), (b"content-length", b"0")]})
            return await send({"type": "http.response.body", "body": b""})
        await self.app(scope, receive, send)


app.add_middleware(OldDomain)
app.add_middleware(CleanPath)
app.add_middleware(HeadAsGet)
from app.edgecache import EdgeCache  # noqa: E402  (Cache-Control for Cloudflare, owner 2026-12-14)
app.add_middleware(EdgeCache)  # added last = outermost: sees every response's final headers
