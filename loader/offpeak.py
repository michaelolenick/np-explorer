"""Keep maintenance off peak (owner, 2026-11-06). Prod reads the same Postgres as the loaders, and a rebuild's
ALTER TABLE, CREATE INDEX, DROP/RENAME or long COPY blocks page queries into their 5-second statement timeout: the
235 timeouts of 2026-11-05 clustered at 13:00-14:00 and 23:00 Central, when rebuilds ran by hand and the nightly
began. Heavy rebuilds call wait() first: between QUIET_END and QUIET_START Central they wait for QUIET_START
(printing why), except all day Saturday and Sunday Central (owner, 2026-11-14: load all weekend), unless NP_NOW=1 is set (an emergency, or a rebuild the owner wants now)."""

from __future__ import annotations

import datetime as dt
import os
import time
from zoneinfo import ZoneInfo

CHICAGO = ZoneInfo("America/Chicago")
# The owner's window for heavy work (2026-11-12): 8 PM Eastern to 9 AM CET, i.e. 19:00 to 02:00 Central
# (the US has gone home, Europe is not up yet). Standard time; a DST mismatch shifts an edge by an hour.
QUIET_START = 19        # 19:00 Central (8 PM Eastern): the quiet hours begin
QUIET_END = 2           # 02:00 Central (9 AM CET): they end


def is_weekend(now: dt.datetime | None = None) -> bool:
    """Saturday and Sunday, Central time: heavy loads run all weekend, no window (owner, 2026-11-14)."""
    now = now or dt.datetime.now(CHICAGO)
    return now.weekday() >= 5


def is_quiet(now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(CHICAGO)
    return is_weekend(now) or now.hour >= QUIET_START or now.hour < QUIET_END


def seconds_until_quiet(now: dt.datetime | None = None) -> float:
    now = now or dt.datetime.now(CHICAGO)
    if is_quiet(now):
        return 0.0
    start = now.replace(hour=QUIET_START, minute=0, second=0, microsecond=0)
    return (start - now).total_seconds()


EASTERN = ZoneInfo("America/New_York")
DL_START_ET = 19        # downloads from government sites (loader/fetch.py): nights and weekends U.S. Eastern, 19:00 to 07:00 ET,
DL_END_ET = 7           # plus the quiet hours above, which the nightly cron (07:30 UTC = 02:30 ET) already sits in


def is_download_quiet(now: dt.datetime | None = None) -> bool:
    """Big downloads (>= FURP_FETCH_BIG_MB): the quiet hours above, or a night (19:00-07:00) or weekend in U.S. Eastern time."""
    now = now or dt.datetime.now(CHICAGO)
    if is_quiet(now):
        return True
    et = now.astimezone(EASTERN)
    return et.weekday() >= 5 or et.hour >= DL_START_ET or et.hour < DL_END_ET


def seconds_until_download_quiet(now: dt.datetime | None = None) -> float:
    now = now or dt.datetime.now(CHICAGO)
    t = now
    for _ in range(48 * 4):
        if is_download_quiet(t):
            return max(0.0, (t - now).total_seconds())
        t += dt.timedelta(minutes=15)
    return 0.0


def wait_download(label: str, status=print, sleep=time.sleep) -> bool:
    """Like wait(), for big downloads: waits for the download window (NP_NOW=1 skips)."""
    if os.environ.get("NP_NOW") == "1":
        return False
    secs = seconds_until_download_quiet()
    if secs <= 0:
        return False
    status(f"{label}: waiting {secs / 60:.0f} min for the download window (nights and weekends U.S. Eastern; NP_NOW=1 runs now)")
    sleep(secs)
    return True


def wait(label: str, status=print, sleep=time.sleep) -> bool:
    """Wait for the quiet hours before a heavy rebuild; True if it waited. NP_NOW=1 skips the wait."""
    if os.environ.get("NP_NOW") == "1":
        return False
    secs = seconds_until_quiet()
    if secs <= 0:
        return False
    status(f"{label}: waiting {secs / 60:.0f} min for the quiet hours ({QUIET_START}:00 Central; NP_NOW=1 runs now)")
    sleep(secs)
    return True
