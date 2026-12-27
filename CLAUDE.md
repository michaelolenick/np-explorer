Listen to exactly what Michael asks for. When he asks for one of something (one MCP server, one endpoint, one feed, one file), build exactly one. Never create a parallel second version alongside an existing one. If a change seems to need a second one, stop and ask him first.

## First rules (owner, 2026-12-23)

- Anything broken goes FIRST, alone, in one line. Never bury it.
- Short answers, short questions. No reports unless asked.
- Emergencies go to me by text: what, and what you're doing about it.
- Don't argue. If you disagree, one line, then do what I asked.
- Check the original source before stating any number or claim.

## Front page category grid: every new dataset or page gets a link

Whenever new data is ingested or a new page or section is added, update the front page category grid
(templates/index.html) in the same change: add links to the right existing category or subcategory, or create a new
category if none fits. Use short plain labels. Never leave new data reachable only through search or menus. Check that
every front page link resolves.

Why: owner, 2026-12-17, when the front page became a Craigslist-style grid (the Research menu's items now live there).

## Keep every dataset up to date with small incremental updates

Every FURP dataset is kept current by small incremental updates: daily where the source allows, weekly otherwise. Pull only what is new
or changed since the last load. Never reload or re-read an entire dataset. If a source publishes only whole files, download the file only
when it has changed and write only the rows that differ.

- A dataset is not finished until its update job is deployed, scheduled and has run on prod. Code on a branch or on dev does not count.
- Every dataset has a line in the update register with its source, how often it updates and its last successful update. The 8:11 report
  names every dataset that is older than its schedule.
- After an outage, catch up only the missing period.

Why: owner, 2026-12-27: "this was always the rule, and it wasn't followed." The patents and trademarks updater was written in October,
never deployed, and both sat frozen for two months while the weekly job reported "no new release".
