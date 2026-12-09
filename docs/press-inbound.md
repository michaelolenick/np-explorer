# Press-release repository: inbound email and operations (2026-12-08)

Pages: /press, /press/search, /press/release/<id>, /press/org/<name>, /press/sources, /press/feed.json (for newsX's The Wire).
Code: app/press.py, loader/press.py (fetching, storing, versions), loader/press_extract.py (reading and cross-references), loader/press_pilot.py (the list).

## Inbound email (press@)
Postmark Inbound posts each message as JSON to `https://furp.org/press/inbound/<PRESS_INBOUND_TOKEN>` (token in .env on dev and prod).
furp.org's MX records point at ImprovMX, so the inbound address needs its own subdomain: MX `inbound.postmarkapp.com` (priority 10) on a subdomain
such as `pr.furp.org`, and the address `press@pr.furp.org`. In Postmark: server settings, Inbound, set the webhook URL above and the inbound domain.
Every message is stored whole in press.emails. A mailing-list confirmation (subject or body asks to confirm or verify a subscription) gets
its link opened once with a GET; anything with a body of 200+ characters becomes a release (deduplicated against the feed copy).

## Commands (dev, in ~/np-explorer, with .env loaded)
python -m loader.press seed | discover [--all] | crawl [--limit N] | xref | nightly | status
Crawl: every 6 h from dev cron; one request at a time, 1.5 s between requests to one host, conditional GET, robots.txt for press-room pages.
