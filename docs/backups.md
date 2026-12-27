# Backups and recovery

Owner's rule, 2026-12-27: at least one copy that FURP's own servers can't delete or change.

| What | Where | When | Kept |
|---|---|---|---|
| Database, every table | furpvault/database | Saturday 6 PM | 40 days, locked for the first 35 |
| Database, changed tables | furpvault/database | other days 8 PM | the same |
| Code with git history, scripts, crontabs, both servers | furpvault/files | daily 5:20 AM | the same |
| Uploads in people's FURP space | furpvault/files/uploads | new ones daily, everything again on the 1st and 16th | the same |
| .env, /etc, SSH keys, both servers | furpvault/secrets | daily 5:20 AM | the same; the servers can't read these back |
| Database, any moment | Azure's own backup of np-explorer-pg-us | continuous | 7 days |

Source files as downloaded are in furprawarchive/furp-raw. The servers hold that account's key, so it is an archive, not a protected backup.

Leaderboards (materialized views) are not copied. They are rebuilt from the tables.

## Who can do what
The servers use their own Azure identities (no stored key). Roles "FURP Backup Writer" (add, read) and "FURP Secrets Writer" (add only), on the
three containers. The account has no working account keys. Only an owner of the Azure subscription can change the store.

## Recovering the database
A deleted or damaged row or table within 7 days: restore Azure's own backup to a new server (portal, np-explorer-pg-us, Restore), copy it over.
Anything worse, from any computer with this repository, psql, zstd and a sign-in to Azure that may read furpvault:
1. Create an Azure Postgres 16 server (2 TB) and allow the extensions pg_trgm, pg_stat_statements and pg_prewarm.
2. `scripts/restore_test.py` does the rest: `load(env, manifest, box)`. Pick the manifest of the last good day: `python scripts/backup.py status`.
3. Point DATABASE_URL in .env at the new server and restart the site.

## Recovering a server
New Ubuntu server, then unpack files/<server>/<day>/code.tar.zst into the home folder, and home.tar.zst and etc.tar.zst (the .env, keys, nginx,
cron) from secrets. Change every key in .env if the old server was broken into.

## Checks
`python scripts/backup.py status`, `python scripts/security_watch.py`, `python scripts/restore_test.py` (first Sunday of the month, on dev). All report to
the top of the 8:11 report.
