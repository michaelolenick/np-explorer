"""One kind of sitemap URL: what loader/sitemap.py streams, how it dates and orders it.

Each group module (loader/smk_*.py) exposes KINDS (a list of Kind) and STATIC (hub paths, a list of str).

The SQL contract (the framework adds the xlinks join, the richness ordering and the file splitting):
  SELECT <whatever path() needs>..., <xkey>, <moddate>, <sk>
    xkey     text: the key this record has in xlinks (xlinks.src_key for src_kind = Kind.xkind), or NULL
    moddate  date: when this record last changed (its own date column), or NULL when the data has none
    sk       any sortable value, unique per row: the stable order inside a richness tier
  The LAST THREE columns are always xkey, moddate, sk. The columns before them are free.
  path(row) gets the whole row tuple and returns the page's FINAL canonical path ("/org/slug-123", never a URL that
  redirects). The SQL must itself leave out: suppressed people/organizations, pages that answer 404/410, pages that
  redirect elsewhere, pages with a noindex tag. The row set is exactly the set of indexable pages of that type.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass
class Kind:
    name: str                       # file prefix: <name>-00001.xml.gz
    sql: str                        # see the contract above; may contain no % except %% (it is run without params)
    path: Callable[[tuple], str]
    requires: tuple = ()            # tables that must exist ("schema.table" fine); the kind is skipped otherwise
    xkind: str | None = None        # xlinks.src_kind of this entity, to count cross-references and date them
    fallback: str | None = None     # lastmod for rows with no date: an ISO date, or a "SELECT <date>" scalar giving when
                                    # the dataset was last loaded. None = the date the kind first appeared in the sitemap.
    per_file: int = 50000
