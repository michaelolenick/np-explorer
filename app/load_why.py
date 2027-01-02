"""Why a load failed, in a few words, from the lines it printed (owner, 2026-12-27: "say WHY a load failed, not just tell Claude").
Standard library only. The first pattern that fits wins; an unknown error is quoted, never guessed at."""
from __future__ import annotations

import re

LOCKED = "another load was running and it did not get its turn"
RULES = [
    (r"another loader is already running|lock (is )?held|\(exit 3\)", LOCKED),
    (r"No space left|disk full|ENOSPC", "the disk was full"),
    (r"MemoryError|out of memory|\(exit 137\)|\bKilled\b", "the server ran out of memory"),
    (r"too many (clients|connections)|remaining connection slots|PoolTimeout", "no free database connection"),
    (r"DependentObjectsStillExist|depend on it", "a leaderboard still uses the table being replaced"),
    (r"statement timeout|QueryCanceled|lock timeout|LockNotAvailable|DeadlockDetected", "the database took too long"),
    (r"(server closed the connection|connection to server|OperationalError)", "lost the database connection"),
    (r"HTTP(?: Error)?[ :]*(?:/[\d.]+ )?(401|403)\b|(401|403) (?:Client Error|Forbidden|Unauthorized)", "the source site refused us (HTTP {})"),
    (r"HTTP(?: Error)?[ :]*(?:/[\d.]+ )?(404|410)\b|(404|410) (?:Client Error|Not Found|Gone)", "the source file moved (HTTP {})"),
    (r"HTTP(?: Error)?[ :]*(?:/[\d.]+ )?(429)\b|(429) (?:Client Error|Too Many)", "the source site said slow down (HTTP {})"),
    (r"HTTP(?: Error)?[ :]*(?:/[\d.]+ )?(5\d\d)\b|(5\d\d) Server Error", "the source site was down (HTTP {})"),
    (r"timed? ?out|Timeout", "the source site did not answer in time"),
    (r"Name or service not known|getaddrinfo|Connection (refused|reset|aborted)|ConnectionError|URLError|SSLError|curl: \(", "could not reach the source site"),
    (r"No such file or directory|FileNotFoundError", "a file it needs is missing"),
    (r"BadZipFile|not a zip|UnicodeDecodeError|JSONDecodeError|ParserError", "the source sent a damaged file"),
    (r"UndefinedColumn|UndefinedTable|KeyError|column .* does not exist", "the source or a table changed its columns"),
]

SITE_DOWN = ("the source site was down", "the source site did not answer", "could not reach the source site")


def known(detail: str) -> str:
    """The reason when a rule fits, else ""."""
    for pat, words in RULES:
        m = re.search(pat, detail, re.I)
        if m:
            code = next((g for g in m.groups() if g and g.isdigit()), "")
            return words.format(code)
    return ""


def why(detail: str) -> str:
    if known(detail):
        return known(detail)
    tail = re.sub(r"^.*?failed \(exit \d+\):?\s*", "", " ".join(detail.split())).strip()
    if tail:
        return "error: " + tail[:70].rstrip()
    m = re.search(r"\(exit (\d+)\)", detail)
    return f"stopped with code {m[1]} and no message" if m else "no reason was logged"


def name_of(detail: str) -> str:
    """Whose error it is when no load claims it: "business registry ak: ak download failed: ..." is the business registry ak."""
    m = re.match(r"([a-z][a-z0-9 /_.-]{2,40}?)(?: failed)?: ", detail)
    return m[1] if m else ""


SHOWN = 8        # 53 names once filled the whole text and pushed the reason out of it (2027-01-02)


def grouped(items: list[tuple[str, str]]) -> list[str]:
    """[(load, reason)] as one phrase per reason, so eight loads stopped by one thing read as one thing."""
    by: dict[str, list[str]] = {}
    for name, reason in items:
        by.setdefault(reason, []).append(name)
    out = []
    for reason, names in by.items():
        names = list(dict.fromkeys(names))
        who = names[0] if len(names) == 1 else f"{len(names)} loads ({', '.join(names[:SHOWN])}" + (f" and {len(names) - SHOWN} more)" if len(names) > SHOWN else ")")
        out.append(f"{who} failed last night: {reason}")
    return out
