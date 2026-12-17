#!/bin/sh
# Install the waiting room on THIS server (prod or dev), idempotent. Run as michael (uses sudo):  ~/np-explorer/scripts/waitroom_install.sh
# Does: secret (once), /etc/np-waitroom.env (which app ports to probe), systemd unit, watchdog cron, gate and locations snippets, http maps.
# It does NOT edit the nginx server block: deploy/nginx/furp.org and dev.furp.org already include the two snippets. Then reload nginx.
set -eu
cd "$(dirname "$0")/.."
scripts/waitroom_nginx.sh
ports=$(ss -ltnH 2>/dev/null | awk '{print $4}' | grep -E '^127\.0\.0\.1:80[0-9][0-9]$' | grep -v ':8090$' | sed 's/.*://' | sort -n | tr '\n' ',' | sed 's/,$//')
[ -n "$ports" ] || ports=8000
[ -f /etc/np-waitroom.env ] || echo "NP_WR_PORTS=$ports" | sudo tee /etc/np-waitroom.env >/dev/null
sudo chmod 755 scripts/waitroom_watchdog.sh
sudo cp deploy/cron/np-waitroom /etc/cron.d/np-waitroom
sudo cp deploy/systemd/np-waitroom.service /etc/systemd/system/np-waitroom.service
sudo systemctl daemon-reload
sudo systemctl enable np-waitroom >/dev/null 2>&1
sudo systemctl restart np-waitroom
sleep 2
systemctl is-active np-waitroom
curl -s http://127.0.0.1:8090/_wr/health; echo
