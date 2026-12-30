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

## Backups the servers cannot delete

FURP keeps ransomware-proof backups in the Azure account furpvault (docs/backups.md). The servers can add a backup there and nothing else: they
can never change or delete one, and every copy is kept at least 35 days.

- Every day only what changed; every Saturday everything. Never re-dump the whole database daily.
- Never give a server, a script or a key the right to delete, overwrite or shorten the retention of backups, and never sign a server in to Azure
  as a person. Changes to the store are made by the owner, from their own computer.
- A new server, database, upload folder or settings file is not finished until it is in the backup.
- A full restore into a scratch database is tested every month and its time reported.
- The 8:11 report names a failed or missing backup, mass file changes or deletions, unusual outbound traffic, and new SSH keys or users.
- SSH is by key only, root cannot sign in, and security patches install themselves on both servers.

Why: owner, 2026-12-27. Until then the only database backups were Azure's own 7 days, and production was signed in to Azure as the account owner, so
whoever took over that server could have deleted the database and its backups together.

## A source outage is not a failure

When a source returns an error, an empty file, or a file far smaller than the last good one, the data FURP holds stays exactly as it is. Never load an
empty or cut-off file over good data.

- Log it and try again by itself every 12 hours until it answers (loader/source.py, scripts/retry_sources.sh). FSIS keeps its one request a night.
- Texts cost money: never text about a source that is down, until the same source has been down for more than 3 days. Then once, naming the source and
  how long (in the 7:10 text). A file older than the one held is no new data, not a failure. Real failures (code errors, bad data) text right away (owner, 2026-12-30).
- The report says "source down, data unchanged, will retry", never "failed". It is STUCK or a REPEAT only when the same source has been
  down for 3 days or more (owner, 2026-12-30); before that it is a note.
- A new loader raises SourceDown when what it got cannot be trusted, and compares the size or row count with what is held before writing anything.

Why: owner, 2026-12-28: NHTSA served empty files and Pennsylvania's payroll site returned HTTP 500, and both were reported as FURP failures.
