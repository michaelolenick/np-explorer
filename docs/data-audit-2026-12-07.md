# Data audit and additions, 2026-12-07 (owner request)

Rule: nothing already loaded and current was reloaded or duplicated; only real gaps were filled. Counts are from the shared database.

## Step 1 audit: what FURP already had

| Area | Source | Years / coverage | Last update | Verdict |
|---|---|---|---|---|
| Campaign finance, federal | FEC bulk files: individual contributions (one partition per two-year cycle), committees (298,784), candidates (77k), committee totals, donor links | cycles 1980 to 2026 | weekly reload of the three open cycles, last 2026-12-07 | current, left alone |
| Campaign finance, state | none | none | | **gap, all 50 states** (see Remaining) |
| Lobbying, federal | Senate LDA filings (about 2.0 million filings, 3.7 million activities, 590k client-years), FARA registrants, principals and short forms | 1999 to 2026 | filings posted through 2026-12-05 | current, left alone |
| Lobbying, state | none | none | | **gap, all 50 states** |
| Business entities (Secretary of State) | state registries in `biz_entities`: 33.4 million entities, 32.6 million people | 12 jurisdictions: AK, CO, CT, DC, FL, IA, MN, NY, OR, PA, TX, VA | nightly for CO, CT, DC, IA, NY, OR, PA, TX, VA (2026-12-06); FL 2026-10-24, MN 2026-10-30, AK 2026-10-26 | **38 states missing**; loaded ones current |
| Corporate subsidiaries and ownership | SEC S-1 entity lists (IPO registrants), UK Companies House PSC (UK only) | S-1: IPO filers | S-1 refreshed with the SEC loader | **no Exhibit 21, no GLEIF**: both added 2026-12-07 |
| SEC filers, insiders, Form D, ADV | SEC financial statement data sets, Forms 3/4/5, Form D, Form ADV | statements 2004 to 2026 | nightly | current, left alone |

## Added in this pass

| Dataset | Source and licence | Records | Refresh |
|---|---|---|---|
| FERC eLibrary dockets and filings | elibrary.ferc.gov JSON search service, public record | filing days 2012 to date (backfill finishes over the next nights) | nightly: last 21 days, then up to 400 backfill days |
| State PUC dockets | TX Interchange, FL PSC Clerk's Office, NY DPS, CA PUC open proceedings | TX 55,133, FL since 1990, NY newest 6,500, CA 412 open | nightly |
| EPA ECHO | echo.epa.gov bulk downloads, public domain | 3,246,314 facilities, 137,365 cases, 202,905 defendants, 265,675 inspections, 22,522 informal actions | nightly, conditional on Last-Modified |
| GLEIF Golden Copy | goldencopy.gleif.org, CC0 1.0 | 3,519,415 entities (367,100 US), 494,781 relationships, 141,603 entities with a parent | weekly |
| SEC Exhibit 21 | sec.gov EDGAR, public domain | latest 10-K of every filer since 2020 (about 8,750 filers) | weekly |
| Regulations.gov | api.regulations.gov v4 | loader written and tested; **needs a free api.data.gov key** in `.env` as `REGULATIONS_API_KEY` | nightly once the key exists |

## Cross-references (xref engine, `loader/xref.py`)

Hard identifiers first: GLEIF registry number to state business registry entity id (EXACT; AK, CO, DC, FL, IA, NY, VA), the same EIN or CIK where a source carries one, then name and state, name and city, address, an SEC filer's unique name, a name alone only for sources that carry no state (FUZZY, labeled), and parent links through GLEIF and Exhibit 21 (FUZZY). Every link says how it was made. Nothing is merged: a link is a pointer, never a join of two records.

## Remaining (needs a decision or paid access)

1. Regulations.gov: free key from api.data.gov (owner signs up; one line in `.env`).
2. Indiana IURC: every search is behind a reCAPTCHA; needs a bulk export requested from the IURC.
3. State campaign finance and state lobbying: no national free source; per-state bulk files exist (for example Texas Ethics Commission, California Cal-Access, Florida Division of Elections, New York State Board of Elections, Washington PDC open data). Not loaded in this pass.
4. Business registries for the other 38 states: loaded one state at a time as each publishes a bulk file.
5. NY DPS reaches only the newest 6,500 matters; California's closed proceedings and filings sit behind a robots disallow and are not read.
