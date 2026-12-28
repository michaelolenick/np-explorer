#!/bin/sh
# Every three hours (deploy/cron/np-source-retry, prod): each load of scripts/nightly.sh whose source was down is tried again with its own line from
# that script, leaderboards included, for a day after the night that found it (owner, 2026-12-28; loader/source.py, loader/datasets.py).
cd "$(dirname "$0")/.." || exit 1
export NP_DEFER=1 NP_RETRY=1
eval "$(sed -n '/^src() {/,/^}/p' scripts/nightly.sh)"
all_years=
.venv/bin/python -m loader.datasets down | while read -r name; do
    [ -n "$name" ] || continue
    line=$(grep -F "src \"$name\" " scripts/nightly.sh | grep -v '^ *#' | head -1 | sed -e "s/^.*\\(src \"$name\" \\)/\\1/" -e 's/; *} *$//' -e 's/ } *$//')
    [ -n "$line" ] || continue                            # a load of scripts/offhours.py: dev tries that one
    echo "=== $(date '+%Y-%m-%d %H:%M') $name: trying the source again"
    eval "$line" < /dev/null
done
