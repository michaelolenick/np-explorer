#!/bin/sh
# Nightly (cron, 01:30 Central). Since 2027-01-02 the loads are a queue: scripts/night_queue.py starts the jobs listed below, at most 3 at once, each after the
# ones it needs, spread over the night and the evening (all day at weekends), with nothing running 7:55 to 8:35 in the morning Eastern.
cd "$(dirname "$0")/.." || exit 1
# Leaderboard rebuilds outside the quiet hours are queued for 19:05 (scripts/deferred_boards.py) instead of sleeping until 19:00
# with the loader lock held, which stopped every later step of the night (found 2026-12-23).
export NP_DEFER=1
# Every source below runs through src NAME COMMAND...: a failure logs one clear line with the exit code and the last error
# line the loader printed (curl and urllib errors carry the HTTP status) and never stops the sources after it.
src() {
    _n=$1; shift
    _t=$(mktemp)
    _try=1; _tries=${NP_TRIES:-1}
    case "$_n" in "fsis recalls") _tries=1;; esac         # one request a night, agreed with FSIS
    # A load that failed is tried again after 2, 10 and 30 minutes, once the database answers (NP_TRIES, set by the queue). Source outages keep their own 12 hours.
    while :; do
        { { NP_STEP="$_n" "$@" 2>&1 1>&3 3>&-; echo $? > "$_t.rc"; } | tee "$_t" >&2; } 3>&1 | tee "$_t.out"
        _c=$(cat "$_t.rc" 2>/dev/null); _c=${_c:-1}
        case "$_c" in 0|9|10|75) break;; esac
        [ "$_try" -lt "$_tries" ] && ! grep -q '^source down: ' "$_t" || break
        case "$_try" in 1) _s=120;; 2) _s=600;; *) _s=1800;; esac
        _try=$((_try + 1))
        echo "$_n: backing off before retry $_try/$_tries of this load, in $((_s / 60)) min" >&2
        sleep "${NP_BACKOFF:-$_s}"
        .venv/bin/python scripts/night_queue.py dbwait
    done
    _w=
    # A source outage is not a failure (owner, 2026-12-28; loader/source.py): the data stays, scripts/retry_sources.sh tries again every 12 hours.
    _d=$(grep '^source down: ' "$_t" | tail -1 | cut -c14-300)
    _o=$(grep '^sources out: ' "$_t" | tail -1 | cut -c14-)
    if [ -n "$_d" ]; then
        echo "$_n: source down, data unchanged, will retry: $_d" >&2
        [ "$_c" -ne 0 ] && _c=75                          # 0 = other sources of the same load did bring rows: its boards are rebuilt
        _w=$_d
    elif [ "$_c" -ne 0 ] && [ "$_c" -ne 9 ] && [ "$_c" -ne 10 ]; then          # 9 = nothing new to load, 10 = changed (the UK loaders)
        _w=$( { grep -iE 'HTTP|curl:|error|exception|another loader|killed|no space' "$_t" || grep -v '^ *$' "$_t"; } | tail -1 | cut -c1-300)
        [ -n "$_w" ] || _w=$({ grep -iE 'failed|error|exception' "$_t.out" || grep -v '^ *$' "$_t.out"; } | tail -1 | cut -c1-300)      # said on stdout only
        [ -n "$_w" ] || _w="stopped without printing anything"
        echo "$_n failed (exit $_c): $_w" >&2
    fi
    rm -f "$_t" "$_t.rc" "$_t.out"
    # The update register (loader/datasets.py): when each dataset last updated; the 8:11 report names the late ones.
    _r=$_c; [ "$_r" = 10 ] && _r=0; [ -n "$_d" ] && _r=75
    NP_SOURCES="$_o" .venv/bin/python -m loader.datasets record "$_n" "$_r" "$_w" < /dev/null > /dev/null 2>&1 || :
    return "$_c"
}
# The start mark: the site check (scripts/health.py) reads only the latest run's lines after it.
echo "=== nightly run $(date -u '+%Y-%m-%d %H:%M') UTC ==="
# The jobs, in order, one a line, read by scripts/night_queue.py (what the "#@" lines mean is said there). $DOW and $DOM are the day the night began (7 = Sunday).
: <<'QUEUE'
# Re-render nginx's fallback pages first so dates in them (the footer year) stay current.
#@ min=1
src "render_static" .venv/bin/python scripts/render_static.py > /dev/null
# The front page snapshot (app/homesnap.py): rebuilt every 5 minutes by cron, and here too so a night's changes show at once.
#@ after=render_static min=1
src "home snapshot" .venv/bin/python -m app.homesnap rebuild --force
# Sundays every IRS year is rechecked (files already downloaded and loaded are skipped); other nights the
# current and previous year.
# The suppression list (loader/suppression.py): the insert guard on people, then a sweep of every other person table, before the
# loads, after the IRS and registry loads, and at the end, so a suppressed person who reappears is removed and logged (hits go in the report).
#@ after=render_static use=people min=8
src "suppression sweep" .venv/bin/python -m loader.suppression sweep
#@ after="suppression sweep" use=people min=66
src "irs nightly" .venv/bin/python scripts/load.py nightly $([ "$DOW" = 7 ] && echo --all-years)
# IRS exempt status for every organization (loader/irs_status.py): the full BMF rows just refreshed above, 990-N
# e-postcards, Pub 78 and auto-revocations (re-downloaded only when the IRS republishes them).
#@ id=sweep2 after="irs nightly" use=people min=8
src "suppression sweep" .venv/bin/python -m loader.suppression sweep
#@ after="irs nightly" min=3
src "irs status" .venv/bin/python -m loader.irs_status
# These two are early because of the clock, not their size (2026-12-31). New York replaces its whole registry about 06:50 Central, and reading it takes 25
# minutes; the Labor Department's files over 100 MB may only be downloaded before 07:00 Eastern (loader/offpeak.py). At the end of the night both came too late.
#@ by=02:30 min=30
src "property" .venv/bin/python -m loader.property_registry update
# Form 5500 retirement and health plans with their financials and fees (loader/form5500.py): the Labor Department's files, only the filings that changed.
#@ by=03:00 min=8
src "form5500" .venv/bin/python -m loader.form5500 update && src "plan boards" .venv/bin/python scripts/load.py boards --only f5500-most-plans,f5500-biggest-plans,f5500-admin-costs,f5500-top-providers,f5500-widest-providers,f5500-nonprofit-plans,f5500-gone-quiet,f5500-federal-awards,f5500-lobbying,ipo-benefit-plans
# Yesterday's bot traffic that passed as human (scripts/reclass_bots.py), before the 07:00 report reads the day.
src "reclass bots" .venv/bin/python scripts/reclass_bots.py --days 1
# SEC Form ADV (loader/adv.py): loads any new filing-data file the SEC has posted (a few a year), then relinks.
#@ use=sec min=3
src "form adv" .venv/bin/python -m loader.adv
# --- SEC data kept current (loader/sec_bulk.py, loader/adv.py) ---
# Weekly, Sunday night: insider Forms 3/4/5 and Form D quarters newer than the last one loaded (a quarter not yet
# published is skipped and tried next week), exec pay from XBRL, derived tables and the SEC leaderboards. Before
# buybacks below, so its insider sales see the new quarters.
# Every night: the days since the newest quarterly set, from EDGAR's daily index (loader/sec_daily.py; owner, 2026-12-27).
#@ use=sec,people
src "sec daily" .venv/bin/python -m loader.sec_daily
# Every night: USPTO's daily trademark files, weekly patent grants and daily assignments not loaded yet (owner, 2026-12-27).
#@ use=people min=15
src "uspto daily" .venv/bin/python -m loader.uspto daily
#@ after="sec daily" use=sec,people min=60
[ "$DOW" = 7 ] && { src "sec refresh" .venv/bin/python -m loader.sec_bulk refresh; }
# IPO registrations (loader/s1.py): the current quarter's EDGAR index, the submissions zip (1.5 GB, weekly) and the ties.
#@ use=sec,links min=5
src "s1 daily" .venv/bin/python -m loader.s1 $([ "$DOW" = 7 ] || echo --skip-companies)
# Every SEC company by name, former name and ticker, and every insider by name (loader/sec_filers.py), from that same zip.
#@ after="s1 daily" use=sec min=20
[ "$DOW" = 7 ] && { src "sec filers" nice -n 15 .venv/bin/python -m loader.sec_filers; }
# Offering terms (loader/s1_terms.py): the prospectus cover pages of registrants not read yet (a few hundred a week), the
# roll-ups onto ipo_companies and ipo_underwriters, then the pricing and underwriter boards (app/ipo_terms_boards.py).
#@ after="s1 daily" use=sec min=10
src "s1 terms" .venv/bin/python -m loader.s1_terms --limit 4000
# Major companies (loader/major_companies.py): the list weekly; every night the filings of those with a new 10-K, 20-F or S-1 are read
# ahead of time for the strategic profile (app/s1profile.py), so their pages load instantly. Bounded to three hours.
#@ after="s1 daily,sec filers" use=sec min=20
src "major companies" .venv/bin/python -m loader.major_companies refresh --budget 10800
#@ after="s1 terms"
src "ipo terms boards" .venv/bin/python scripts/load.py boards --only ipo-biggest,ipo-priced-below-range,ipo-priced-above-range,ipo-busiest-underwriters
# CMS Care Compare (loader/cms.py, owner 2026-12-16): CMS republishes monthly; checked nightly, only files whose catalog date moved are read and only the rows that differ written,
# reload and rebuild the care boards.
{ src "cms care compare" .venv/bin/python -m loader.cms update && src "care boards" .venv/bin/python scripts/load.py boards --only care-nh-largest-fines,care-nh-most-citations,care-companies-most-homes,care-hospitals-readmissions; }
# Every night since 2026-12-27 (owner: "ALWAYS keep FURP to date. Short daily checks so there's never too much to upload at once"): devices, Orange
# Book, clinical trials, vehicles, water, radio licenses, Exhibit 21 and FRED each ask their source first and stop (exit 9) when nothing changed.
# The notes below that say "Sundays" describe how often the SOURCE used to be asked. Still weekly or monthly: sources that only publish whole files that rarely.
# FDA medical devices (loader/fdadevice.py, owner 2026-12-17): openFDA exports weekly; nightly, only new and changed records, then the device boards.
src "fda devices" .venv/bin/python -m loader.fdadevice update && src "device boards" .venv/bin/python scripts/load.py boards --only devices-most-clearances,devices-most-class1-recalls,devices-most-recalled-types,devices-longest-reviews
# FDA Orange Book (loader/orangebook.py, owner 2026-12-17): the FDA updates the files monthly; Sundays check Last-Modified, reload only when changed, rebuild the boards
# (the years-left board is also rebuilt weekly, since its value moves with the date).
src "orange book" .venv/bin/python -m loader.orangebook update; ob_rc=$?; { [ "$ob_rc" = 0 ] || [ "$DOW" = 7 ]; } && { src "orange book boards" .venv/bin/python scripts/load.py boards --only orangebook-most-patents,orangebook-longest-protection,orangebook-companies-most-patents,orangebook-companies-most-products; }
# ClinicalTrials.gov (loader/clinicaltrials.py, owner 2026-12-17): nightly, only the studies updated since the last run, then the boards.
src "clinicaltrials" .venv/bin/python -m loader.clinicaltrials update && src "trials boards" .venv/bin/python scripts/load.py boards --only trials-sponsors-most-studies,trials-sponsors-missing-results,trials-sponsors-most-terminated,trials-largest
# NHTSA recalls, investigations and complaints (loader/nhtsa.py, owner 2026-12-17): published daily; nightly, only the rows that differ, then the boards.
src "nhtsa" .venv/bin/python -m loader.nhtsa update && src "nhtsa boards" .venv/bin/python scripts/load.py boards --only nhtsa-manufacturers-most-recalls,nhtsa-recalls-most-vehicles,nhtsa-models-most-complaints,nhtsa-models-most-deaths
# EPA UCMR drinking water testing (loader/ucmr.py, owner 2026-12-17): nightly check, only the rows that differ when EPA republished a zip, then the boards.
src "ucmr" .venv/bin/python -m loader.ucmr update && src "ucmr boards" .venv/bin/python scripts/load.py boards --only water-highest-pfoa,water-highest-pfos,water-most-pfas-compounds,water-highest-total-pfas
# FCC radio licenses (loader/fcculs.py, owner 2026-12-17): nightly, the FCC's daily change files, then the boards.
src "fcc uls" .venv/bin/python -m loader.fcculs download load summarize --if-changed && src "fcc boards" .venv/bin/python scripts/load.py boards --only spectrum-most-licenses,spectrum-most-land-mobile,spectrum-most-microwave,spectrum-newest-grants
# SBIR.gov awards (loader/sbir.py, owner 2026-12-17): every night the file's Last-Modified is checked (SBIR.gov republishes about weekly); a changed file is reloaded and the SBIR boards rebuilt.
src "sbir" .venv/bin/python -m loader.sbir update && src "sbir boards" .venv/bin/python scripts/load.py boards --only sbir-biggest-firms,sbir-phase2-firms,sbir-defense-firms,sbir-recent-firms,sbir-most-awards
# SAM.gov entity registrations (loader/sam.py, owner 2026-12-17): the public monthly extract (first Sunday of the month); a new file is downloaded and loaded nightly-checked, then Sundays the federal award totals per UEI are rebuilt and the SAM boards refreshed.
src "sam" .venv/bin/python -m loader.sam nightly
#@ after=sam min=20
[ "$DOW" = 7 ] && { src "sam federal totals" .venv/bin/python -m loader.sam summarize && src "sam boards" .venv/bin/python scripts/load.py boards --only sam-biggest-registrants,sam-8a-biggest,sam-hubzone-biggest,sam-woman-owned-biggest,sam-veteran-biggest; }
# IPO and benefit plan leaderboards (app/ipo_boards.py, app/form5500_boards.py): weekly, after the S-1 and SEC refreshes
# above. The private fund boards (sec-adv-*, app/fund_boards.py) are refreshed by loader.sec_bulk's boards step.
#@ after="s1 daily,form5500,sec refresh" min=15
[ "$DOW" = 7 ] && { src "ipo/5500 boards" .venv/bin/python scripts/load.py boards --only ipo-most-amended,ipo-longest-withdrawn,ipo-serial-registrants,ipo-federal-awards,ipo-lobbying,ipo-nonprofit-insiders,ipo-benefit-plans,f5500-most-plans,f5500-nonprofit-plans,f5500-gone-quiet,f5500-federal-awards,f5500-lobbying,f5500-biggest-plans,f5500-admin-costs,f5500-top-providers,f5500-widest-providers,banks-largest,banks-most-offices,banks-most-profitable,banks-costliest-failures; }
# Monthly, from the 5th: the SEC's monthly adviser reports (posted on the 1st or 2nd), any not loaded yet, then
# relinks. Retried every night until a run succeeds for the month (done-marker per month).
#@ after="form adv" use=sec min=10
adv_done=/data/raw/.adv-monthly-$(date -u +%Y-%m); [ "$DOM" -ge 5 ] && [ ! -e "$adv_done" ] && { src "form adv monthly" .venv/bin/python -m loader.adv --monthly && touch "$adv_done"; }
# --- end SEC data ---
# Form D and ADV people in person search (loader/fund_people.py): after the Form D and ADV loads above, and nightly
# because re-clustering can renumber the people they link to.
#@ after="irs nightly,form adv,sec daily,sec refresh,form adv monthly" use=people min=2
src "fund people" .venv/bin/python -m loader.fund_people
# Nearby + Similar (loader/similar.py): organizations placed by ZIP, word frequencies of the 990 text index, and
# funder-recipient links, after the IRS and grants loads.
#@ after="irs nightly,irs status" min=4
src "similar" .venv/bin/python -m loader.similar
# Share buybacks (loader/buybacks.py): new Financial Statement Data Sets, 10b5-1 flags, 8-K announcements and
# monthly repurchase tables from new filings, then insider sales against buybacks.
#@ after="sec daily,sec refresh,s1 daily" use=sec min=17
src "buybacks" .venv/bin/python -m loader.buybacks run
# Securities registration (loader/registrations.py): the SEC broker-dealer list (monthly) and the IAPD
# compilation reports (daily), other business names, links to people and firms.
#@ use=sec,people min=3
src "registrations" .venv/bin/python -m loader.registrations
# State business registries (loader/business_registry.py): nightly, only the records each state changed; states that replace their whole set are compared at most weekly.
#@ use=people min=20
src "business registry" .venv/bin/python -m loader.business_registry
# Minnesota business registry (loader/minnesota_registry.py): a file the owner requests from the state and drops in
# /bulk/registry/mn/YYYY-MM-DD/ (docs/minnesota-business-layout.md). Checked nightly; loads only when the newest file
# isn't the one last loaded.
#@ after="business registry" use=people min=1
src "minnesota registry" .venv/bin/python -m loader.minnesota_registry --if-new
#@ id=sweep3 after="business registry,minnesota registry,registrations,fund people,sec daily,uspto daily" use=people min=8
src "suppression sweep" .venv/bin/python -m loader.suppression sweep
# FARA registrations (loader/fara.py): the Justice Department's three bulk files (a few MB, updated daily), then links.
src "fara" .venv/bin/python -m loader.fara
# FDIC BankFind (loader/fdic.py, owner 2026-12-16): the public API; one nightly update of what changed (banks, branches, failures, the quarterly
# financials and the Summary of Deposits; the Call Report data appears about six weeks after quarter end).
src "fdic" .venv/bin/python -m loader.fdic update
# UK companies (loader/uk_companies.py, owner 2026-11-14): Companies House's monthly Free Company Data snapshot and PSC snapshot. One
# page listing check a night; when a new snapshot is published: reload, summaries, cross-references; then the UK company boards
# (exit 10 = changed, 0 = unchanged). NP_NOW=1: the night already is the quiet window.
#@ use=links min=20
src "uk companies" env NP_NOW=1 .venv/bin/python -m loader.uk_companies nightly; ukco_rc=$?; [ "$ukco_rc" = 10 ] && { src "uk company boards" env NP_NOW=1 .venv/bin/python scripts/load.py boards --only uk-companies-new-by-sic,uk-psc-networks,uk-company-status-by-region; }
# EPA ECHO (loader/epa.py, owner 2026-12-07): the exporter, case and registry zips; a conditional check on Last-Modified, and only when EPA has
# republished: reload (each table is built beside the live one and swapped), then the defendant rollup.
#@ min=13
src "epa" .venv/bin/python -m loader.epa nightly
# FERC eLibrary dockets (loader/ferc.py, owner 2026-12-07): re-read the last 21 filing days (late postings), then the docket and party rollups.
#@ min=3
src "ferc" .venv/bin/python -m loader.ferc nightly
# State utility commission dockets (loader/puc.py): Texas, Florida, New York, California; each state's rows replaced from its public docket system.
#@ min=6
src "puc" .venv/bin/python -m loader.puc nightly
# GLEIF Golden Copy (loader/gleif.py, owner 2026-12-07): nightly, from GLEIF's change files; the whole file only when the counts disagree.
src "gleif" .venv/bin/python -m loader.gleif nightly
# Regulations.gov rulemaking dockets and organization comments (loader/regs.py): what changed since the last run; REGULATIONS_API_KEY in .env on prod.
#@ min=11
src "regulations" .venv/bin/python -m loader.regs nightly
# SEC Exhibit 21 subsidiary lists (loader/ex21.py, owner 2026-12-07): weekly (Sunday night), the filers with a 10-K not yet read.
#@ use=sec min=3
src "ex21" .venv/bin/python -m loader.ex21 refresh
# Companies House officers and profiles (loader/uk_officers.py, owner 2026-11-14): ONE fetcher runs continuously on dev (dev and prod share one
# API key and its 600-requests-per-5-minutes limit; a Postgres advisory lock keeps a second copy out). `ensure` restarts it if it is not running
# (only on the box with ~/claude_scripts/companies_house/RUN_HERE; dev's cron also runs it every 3 minutes). Then officer_stats, the officer
# cross-references (published after the first manual publish) and the three officer boards.
#@ min=1
src "uk officers ensure" .venv/bin/python -m loader.uk_officers ensure
#@ after="uk companies,uk officers ensure" min=3
src "uk officers enqueue" .venv/bin/python -m loader.uk_officers enqueue
#@ after="uk officers enqueue" use=links min=4
src "uk officers xref" .venv/bin/python -m loader.uk_officers_xref refresh
#@ after="uk officers xref"
src "uk officer boards" .venv/bin/python scripts/load.py boards --only uk-officers-most-appointments,uk-officers-also-trustees,uk-officers-also-us
# Open Payments (loader/openpayments.py) is reloaded by hand when CMS publishes (June and January): 100 million rows.
# UK charities (loader/uk_charities.py, owner 2026-11-14): one conditional download per Charity Commission extract file (nothing is
# fetched when Last-Modified/ETag are unchanged); only when the register changed: reload, summary, UK to US matches, xlinks rows,
# then the UK boards (exit 10 = changed, 0 = unchanged). NP_NOW=1: the night already is the quiet window.
#@ use=links min=6
src "uk charities" env NP_NOW=1 .venv/bin/python -m loader.uk_charities nightly; uk_rc=$?; [ "$uk_rc" = 10 ] && { src "uk boards" env NP_NOW=1 .venv/bin/python scripts/load.py boards --only uk-largest-income,uk-most-trustees,uk-fastest-growing,uk-staff-over-60k,uk-with-us-counterpart,uk-us-grants,uk-income-by-region; }
# USDA FSIS meat, poultry and egg recalls (loader/fsis_recalls.py): ONE request a night to the FSIS recall API, as agreed
# with FSIS (owner, 2026-11-02; done-marker per day); new and changed recalls upserted, then firms, links and boards.
#@ min=1
src "fsis recalls" .venv/bin/python -m loader.fsis_recalls
# Tariffs (loader/tariff.py, owner 2026-12-22): new Federal Register actions and Census import months (monthly; big files wait for the
# download window), then the company cross-links on Sundays.
#@ min=1
src "tariff actions" .venv/bin/python -m loader.tariff actions
#@ after="tariff actions" min=2
src "tariff imports" .venv/bin/python -m loader.tariff imports
#@ after="tariff imports" use=links min=20
src "tariff links" .venv/bin/python -m loader.tariff link
# USPTO patents and trademarks (loader/uspto.py): weekly, Sunday night, like the business registries. One listing
# request per product; a product reloads only when USPTO has published a newer release (quarterly or yearly).
#@ after="uspto daily" min=10
[ "$DOW" = 7 ] && { src "uspto refresh" .venv/bin/python -m loader.uspto refresh; }
# Public pension private equity reports (loader/pensions.py): the 1st of each month (CalPERS quarterly, CalSTRS yearly).
#@ min=46
[ "$DOM" = 01 ] && { src "pensions" .venv/bin/python -m loader.pensions; }
# GDELT news (loader/gdelt.py, owner 2026-11-14): yesterday's GKG files filtered and loaded (NP_NOW=1: the loader waits for the quiet hours itself
# on weekdays), the per-entity counts and the /news-index totals rebuilt; the name dictionaries are rebuilt every Sunday.
#@ min=30
[ "$DOW" = 7 ] && { src "gdelt dict" .venv/bin/python -m loader.gdelt dict && src "gdelt maps" .venv/bin/python -m loader.gdelt maps; }
# FRED (loader/fred.py): nightly: new observations for every series FRED has updated since the last fetch
# (county unemployment arrives monthly), then fred.area_latest, fred.county_trend and the FRED boards. Needs FRED_API_KEY in .env.
#@ min=2
src "fred refresh" .venv/bin/python -m loader.fred refresh
#@ id=sweep4 after="sweep3,uk charities,uk companies,fara,fred refresh" use=people min=8
src "suppression sweep" .venv/bin/python -m loader.suppression sweep
# State and city payroll (loader/gov_payroll.py): only the sources that published, only the rows that differ.
#@ min=15
src "gov payroll" .venv/bin/python -m loader.gov_payroll update && src "pay boards" .venv/bin/python scripts/load.py boards --only uni-top-paid,uni-athletics,coaches,uni-admin-faculty,uni-pay-jump,schools
# The datasets that had no schedule until 2026-12-27 (owner: keep every dataset up to date). Each asks its source what is new first; the ones whose
# source moves slowly look weekly by themselves and answer "nothing new" (exit 9) in between.
#@ use=sec,links min=1
src "sellers" .venv/bin/python -m loader.sellers update
#@ use=links min=2
src "maib" .venv/bin/python -m loader.maib update
#@ min=2
src "south africa" .venv/bin/python -m loader.za_pmg update
src "open payments" .venv/bin/python -m loader.openpayments update
src "school districts" .venv/bin/python -m loader.k12 update
src "college data" .venv/bin/python -m loader.cohort_default update && src "school boards" .venv/bin/python scripts/load.py boards --only schools
src "tuition" .venv/bin/python -m loader.tuition update
src "geography" .venv/bin/python -m loader.geo update
#@ use=links min=2
src "wikipedia" .venv/bin/python -m loader.wikipedia update && src "wikipedia boards" .venv/bin/python scripts/load.py boards --only wikipedia-nonprofit-leaders,wikipedia-notable-boards,wikipedia-big-nonprofits
# End-to-end email signup with real delivery (scripts/signup_e2e.py): a failure, or no run, is an urgent STUCK line in the daily report (owner, 2026-11-28).
#@ min=2
src "signup e2e" .venv/bin/python scripts/signup_e2e.py
# Press-release repository (loader/press.py, owner 2026-12-08): crawl due feeds and press rooms, read new releases, link them.
#@ min=1
src "press" .venv/bin/python -m loader.press nightly
# Raw intake archive (loader/rawarchive.py, owner 2026-12-18): re-upload any download whose upload failed earlier (the files are still on disk), then one
# stderr line per upload failure of the last 24 hours so the report shows it. Never affects the loaders above (they already parsed from their local copy).
#@ min=1
src "raw archive retry" .venv/bin/python -m loader.rawarchive retry
#@ after="raw archive retry" min=1
src "raw archive check" .venv/bin/python -m loader.rawarchive check
# A load that failed tonight reaches the owner now, by text (owner, 2026-12-25: one failed for nights before anyone was told): one retry
# where there is one, then the text. Before the steps below, which can wait until 19:00. It runs again at the very end for those.
#@ after=* min=1
src "load check" .venv/bin/python scripts/health.py --loads
# LAST: the rebuilds that wait for the quiet hours (19:00 Central) when the night ran long; nothing after them has to wait.
# GDELT news, yesterday's files (loader/gdelt.py): on weekdays it waits for the quiet hours itself, so it is here and not above.
#@ after="load check,gdelt dict" use=links part=evening min=4
src "gdelt daily" .venv/bin/python -m loader.gdelt daily
# Federal subawards (loader/usasub.py, owner request 2026-12-17): only the changes of the last days, from the API, then the roll-ups and boards.
# Here and not above: USAspending's download queue can take over an hour. Its API refuses the dev server, so this runs on prod.
#@ part=evening min=20
{ src "usasub" .venv/bin/python -m loader.usasub update && src "usasub boards" .venv/bin/python scripts/load.py boards --only usasub-biggest-recipients,usasub-nonprofit-recipients,usasub-passthrough-primes,usasub-agencies; }
# Cross-links between the four datasets above and the rest of the site (loader/xlinks.py), after the loads and links.
#@ after="gdelt daily,usasub" use=links,people part=evening min=35
src "xlinks" .venv/bin/python -m loader.xlinks
# The continuous cross-referencing engine (loader/xref.py, owner 2026-11-13): every record kind to every other, and to
# its interests. Dev sweeps new records every two hours (its crontab); the full rebuild runs here weekly, Sunday night,
# after the xlinks rebuild above (NP_NOW=1: the night already is the quiet window).
#@ after=xlinks use=links part=evening min=120
[ "$DOW" = 7 ] && { src "xref rebuild" env NP_NOW=1 .venv/bin/python -m loader.xref rebuild; }
#@ after="xlinks,xref rebuild" use=links part=evening min=4
src "xref sweep" .venv/bin/python -m loader.xref sweep --budget 600
# NTEE codes (loader/ntee.py): the taxonomy, nonprofit_ntee (published + inferred) and the category counts. The
# inference run itself is by hand ("loader.ntee infer --budget N").
#@ after=xlinks part=evening min=2
src "ntee" .venv/bin/python -m loader.ntee all
# The categories page's "across datasets" counts (app/categories.py build_cross_dataset_counts): minutes of joins.
#@ after=ntee part=evening min=5
src "category xref counts" .venv/bin/python -c "from app import categories; categories.build_cross_dataset_counts()"
# Abbreviations and full names (loader/name_aliases.py): "IBM" = International Business Machines, after the registry
# loads above. The registry pairs are recomputed only when the registry tables changed.
#@ after=ntee part=evening min=30
src "name aliases" .venv/bin/python -m loader.name_aliases
#@ id="last load check" after=* part=evening min=1
src "load check" .venv/bin/python scripts/health.py --loads
QUEUE
.venv/bin/python scripts/night_queue.py run
rc=$?
# The closing mark: app/report.py reads it (a night that ends without it did not finish).
echo "=== nightly done (exit $rc) $(date -u '+%Y-%m-%d %H:%M') UTC ==="
exit "$rc"
