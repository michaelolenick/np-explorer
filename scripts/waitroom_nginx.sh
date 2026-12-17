#!/bin/sh
# Install the waiting room's nginx pieces on THIS server: the gate snippet (with the secret from /etc/np-waitroom.secret), the locations snippet and the
# http-level maps. Called by scripts/waitroom_install.sh and scripts/nginx-apply.sh (before nginx -t). Does not reload nginx.
set -eu
cd "$(dirname "$0")/.."
[ -f /etc/np-waitroom.secret ] || { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' | sudo tee /etc/np-waitroom.secret >/dev/null; }
sudo chown root:michael /etc/np-waitroom.secret && sudo chmod 640 /etc/np-waitroom.secret
sudo mkdir -p /etc/nginx/snippets
SECRET=$(cat /etc/np-waitroom.secret)
sed "s/__WR_SECRET__/$SECRET/" deploy/nginx/np-waitroom-gate.conf | sudo tee /etc/nginx/snippets/np-waitroom-gate.conf >/dev/null
sudo chown root:root /etc/nginx/snippets/np-waitroom-gate.conf && sudo chmod 640 /etc/nginx/snippets/np-waitroom-gate.conf
sudo cp deploy/nginx/np-waitroom-locations.conf /etc/nginx/snippets/np-waitroom-locations.conf
sudo cp deploy/nginx/np-waitroom.conf /etc/nginx/conf.d/np-waitroom.conf
