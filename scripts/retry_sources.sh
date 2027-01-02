#!/bin/sh
# Every hour (deploy/cron/np-source-retry, prod), each load of scripts/nightly.sh whose source has been down since a try 12 hours ago is tried again with its own line from
# that script, leaderboards included, until it answers (owner, 2026-12-30; loader/source.py, loader/datasets.py).
cd "$(dirname "$0")/.." || exit 1
export NP_DEFER=1 NP_RETRY=1
.venv/bin/python scripts/night_queue.py clear || exit 0          # 7:55 to 8:35 in the morning Eastern: the next hour will do
export DOW="$(date +%u)" DOM="$(date +%d)"
# So is each load that put off a big download until the download window (loader/fetch.py DEFERRED), once the window is open.
{ .venv/bin/python -m loader.datasets down; .venv/bin/python -c 'from loader import fetch; print(*fetch.take_deferred(), sep="\n")'; } | awk 'NF && !seen[$0]++' | while read -r name; do
    [ -n "$name" ] || continue
    line=$(grep -F "src \"$name\" " scripts/nightly.sh | grep -v '^ *#' | head -1 | sed -e "s/^.*\\(src \"$name\" \\)/\\1/" -e 's/; *} *$//' -e 's/ } *$//')
    [ -n "$line" ] || continue                            # a load of scripts/offhours.py: dev tries that one
    echo "=== $(date '+%Y-%m-%d %H:%M') $name: trying the source again"
    fn=$(sed -n '/^src() {/,/^}/p' scripts/nightly.sh)
    .venv/bin/python scripts/night_queue.py slot sh -c "$fn
$line" < /dev/null
done
