# Protection removed 2026-12-05 (owner, urgent)

A journalist was refused on furp.org. Real users must never be blocked, so these rules were removed. The originals
are in this folder for review; restore a rule only if it cannot reach a person.

| Removed | What it did | How a person could hit it |
|---|---|---|
| `np_scrape` (nginx) | one shared budget of 2 requests a second for person pages with no Referer and a Macintosh browser agent | any Mac visitor following an email, Slack or app link shared the budget with a scraper network and got 429 |
| `np_heavy`, `np_frag`, `np_dynamic`, `np_crawl` (nginx) | 30 a minute (search, person pages), 120 a minute (popups, other pages), 600 for crawlers, per IP | shared office, VPN or news-organization IP |
| `limit_conn np_conn 20` | 20 connections per IP | newsroom behind one IP (now 300) |
| `np_block_ua` + `np-bad-agents.conf` | 403 for empty user agents and 20 named scrapers (SemrushBot among them) | an unusual or empty agent |
| `np_block_ref` | 403 for a Referer of exactly `https://furp.org` or `http://furp.org` | privacy browsers and extensions that trim Referer to the origin |
| fail2ban `np-ratelimit` (20 429s in 5 minutes, 1 hour ban on all ports) | banned the IP at the firewall, so the site looked down | the shared-budget 429s above counted toward it |
| app `limiter` on `/api/` and `/mcp` | about 1 request a second | an API user |
| 429 page "Slow down" | blunt wording | replaced by "Something went wrong" with a contact link |

Kept: ONE ceiling per IP, 900 requests a minute sustained (burst 600), nginx zone `np_ceiling`; 300 connections per IP;
fail2ban only after 600 ceiling refusals in 10 minutes (10 minute ban); the app's cost and spam caps on the AI explanation
buttons, the contact form, signup and donation forms (not page access).

Risk accepted: on 2026-11-04 and 2026-11-12 a distributed scraper (thousands of IPs, two requests each) slowed the site;
per-IP ceilings do not stop that shape. Watch the daily report's traffic section and the home page response time.
Files here: `np-limits.conf`, `furp.org.nginx`, `fail2ban-np-explorer.conf`, `np-bad-agents.conf` (the originals).
