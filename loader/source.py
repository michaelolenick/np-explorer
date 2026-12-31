"""Source outages are not failures (owner, 2026-12-28). When a source answers with an error, an empty file, or a file far smaller than the last good
one, the data held stays untouched, one line is logged ("source down: ..."), and the load is tried again every 12 hours until it answers.
Nobody is texted about it, unless one source stays down for more than 3 days: then once, in the 7:10 text (owner, 2026-12-30).

  SourceDown          raise it when what the source sent can't be trusted (the loaders' "the new file has 3 rows, 9,000 are loaded" checks do)
  is_down(e)          is this exception the source's doing (HTTP error, no connection, damaged file) rather than ours?
  Problems            for loaders that read several sources: collect what went wrong, then return problems.code(changed)
  EXIT = 75           what scripts/nightly.sh's src() returns for it; loader/datasets.py counts the nights, scripts/retry_sources.sh tries again

A loader that dies of a source error needs no code of its own: loader/__init__.py installs hook() for `python -m loader.*`.
"""
from __future__ import annotations

import re
import sys

EXIT = 75
MARK = "source down: "
OUT = "sources out: "                             # which of a load's sources, for the register: each has its own count of days
NETWORK = {"requests.exceptions": "RequestException", "httpx": "HTTPError", "urllib.error": "URLError", "http.client": "HTTPException",
           "ssl": "SSLError", "zipfile": "BadZipFile", "json.decoder": "JSONDecodeError"}
OURS = re.compile(r"busy with another transfer|run download first|deferred")


class SourceDown(RuntimeError):
    """The source sent an error, nothing, or far less than it should have. Nothing was changed."""


def is_down(e: BaseException | None) -> bool:
    while e is not None:
        if type(e).__name__ == "RobotsDisallowed" or OURS.search(str(e)):
            return False
        if isinstance(e, (SourceDown, ConnectionError)) or (type(e).__module__, type(e).__name__) == ("loader.fetch", "FetchError"):
            return True
        for c in type(e).__mro__:
            if any(c.__module__.split(".")[0] == m.split(".")[0] and c.__name__ == n for m, n in NETWORK.items()):
                return True
        if isinstance(e, OSError) and re.search(r"\bHTTP \d{3}\b|timed out", str(e)):
            return True
        e = e.__cause__
    return False


def words(e: BaseException) -> str:
    """One line, with no web address parameters (some carry keys)."""
    return re.sub(r"\?\S+", "", " ".join(str(e).split()))[:220] or type(e).__name__


class Problems:
    def __init__(self, what: str, status=print):
        self.what, self.status, self.down, self.failed = what, status, {}, {}

    def add(self, label: str, e: BaseException) -> None:
        if is_down(e):
            self.down[label] = words(e)
            self.status(f"{self.what} {label}: source down, data unchanged: {words(e)}")
        else:
            self.failed[label] = f"{type(e).__name__}: {words(e)}"
            self.status(f"{self.what} {label} failed: {self.failed[label]}")

    def __bool__(self) -> bool:
        return bool(self.down or self.failed)

    def code(self, changed) -> int:
        """1: something of ours failed. 0: rows written, 9: nothing new; with a source down also the line src() reads, and 75 instead of 9."""
        if self.failed:                                        # the last line on stderr is the reason src(), the report and the text give
            print(f"{self.what} failed: " + "; ".join(f"{k}: {v}" for k, v in self.failed.items())[:280], file=sys.stderr, flush=True)
            return 1
        if self.down:
            print(MARK + "; ".join(f"{k} ({v})" for k, v in self.down.items())[:280], file=sys.stderr, flush=True)
            print(OUT + "; ".join(k.replace(";", ",") for k in self.down), file=sys.stderr, flush=True)
            return 0 if changed else EXIT
        return 0 if changed else 9


def hook(kind, e, tb) -> None:
    if is_down(e):
        print(MARK + words(e), file=sys.stderr, flush=True)         # no traceback: nothing of ours broke
    else:
        sys.__excepthook__(kind, e, tb)


def install() -> None:
    argv = getattr(sys, "orig_argv", [])
    if any(a.startswith("loader.") for a in argv[1:4]) or any(a.endswith("scripts/load.py") for a in argv[1:4]):
        sys.excepthook = hook
