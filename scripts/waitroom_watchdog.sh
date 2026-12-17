#!/bin/sh
# Fail-safe for the waiting room (cron, every 30 seconds, root): if the flag file says "closed to new visitors" but the daemon has stopped
# beating (dead or hung), remove the flag so the site opens. systemd restarts the daemon; this covers the minute before it is back.
F=/run/np-waitroom
[ -f "$F/on" ] || exit 0
now=$(date +%s)
beat=$(stat -c %Y "$F/beat" 2>/dev/null || echo 0)
age=$((now - beat))
if [ "$age" -gt 20 ]; then
    rm -f "$F/on"
    logger -t np-waitroom "daemon heartbeat stale (${age}s): waiting room closed by the watchdog"
fi
