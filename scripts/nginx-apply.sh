#!/bin/sh
# Install the repo's production nginx config and reload safely. Run ON production:
#     ~/np-explorer/scripts/nginx-apply.sh
# Backs up the live files, installs deploy/nginx/*, runs nginx -t, reloads, then checks
# that the reload really took: nginx -t can pass while a reload still fails (e.g. a
# changed limit_req_zone key logs [emerg] and keeps the old config). On any failure the
# backup goes back and nginx is reloaded on it.
set -eu
cd "$(dirname "$0")/.."
FILES="np-limits.conf:/etc/nginx/conf.d/np-limits.conf
gzip.conf:/etc/nginx/conf.d/gzip.conf
np-proxy.conf:/etc/nginx/snippets/np-proxy.conf
np-bad-agents.conf:/etc/nginx/np-bad-agents.conf
np-scraper-nets.conf:/etc/nginx/np-scraper-nets.conf
furp.org:/etc/nginx/sites-available/furp.org"
# the connector host, once its certificate exists (2026-12-23)
[ -f /etc/letsencrypt/live/mcp.furp.org/fullchain.pem ] || sudo test -f /etc/letsencrypt/live/mcp.furp.org/fullchain.pem && FILES="$FILES
mcp.furp.org:/etc/nginx/sites-available/mcp.furp.org"
[ -f /etc/nginx/np-cloudflare.conf ] || sudo cp deploy/nginx/np-cloudflare.conf /etc/nginx/np-cloudflare.conf   # live copy is written weekly by scripts/cf_refresh.py
[ -f /etc/nginx/np-dc-ranges.conf ] || echo "# written by scripts/update_dc_ranges.py" | sudo tee /etc/nginx/np-dc-ranges.conf >/dev/null
[ -f /etc/nginx/np-openai.conf ] || echo "# written by scripts/update_crawler_ips.py" | sudo tee /etc/nginx/np-openai.conf >/dev/null
[ -f /etc/nginx/np-goodbots.conf ] || echo "# written by scripts/update_crawler_ips.py" | sudo tee /etc/nginx/np-goodbots.conf >/dev/null
sudo mkdir -p /var/cache/nginx/furp /var/cache/nginx/furp-sitemaps && sudo chown www-data:www-data /var/cache/nginx/furp /var/cache/nginx/furp-sitemaps
scripts/waitroom_nginx.sh        # waiting room: gate snippet (with its secret), locations, http maps (2026-12-17)
BACKUP="/root/nginx-bak-$(date +%Y%m%d%H%M%S)"
sudo mkdir -p "$BACKUP"
echo "$FILES" | while IFS=: read -r src dest; do
    [ -f "$dest" ] || sudo touch "$dest"      # a file new in this release has nothing to back up yet
    sudo cp -p "$dest" "$BACKUP/$(basename "$dest")"
    sudo cp "deploy/nginx/$src" "$dest"
done

restore() {
    echo "$1: restoring $BACKUP" >&2
    echo "$FILES" | while IFS=: read -r src dest; do sudo cp -p "$BACKUP/$(basename "$dest")" "$dest"; done
    sudo nginx -t >/dev/null 2>&1 && sudo systemctl reload nginx
    exit 1
}

sudo nginx -t 2>/tmp/nginx-t.out || { cat /tmp/nginx-t.out >&2; restore "nginx -t failed"; }
since="$(date '+%Y/%m/%d %H:%M:%S')"
before="$(pgrep -f 'nginx: worker' | sort | tr '\n' ' ')"
sudo systemctl reload nginx || restore "reload failed"
sleep 4
if sudo awk -v t="$since" '$1" "$2 >= t' /var/log/nginx/error.log | grep -E '\[(emerg|alert|crit)\]' | grep -vE 'unlink\(\) .*\(2: No such file or directory\)' >&2; then   # purged cache files: harmless
    restore "nginx logged an error on reload"
fi
after="$(pgrep -f 'nginx: worker' | sort | tr '\n' ' ')"
[ "$before" != "$after" ] || restore "workers did not restart (the reload did not take)"
echo "nginx config applied and reloaded (backup in $BACKUP)"
