"""/sitemap.xml and /sitemaps/<file>: served from furp.org, fetched from the private Azure container `sitemaps`.

The sitemap files live in Azure Blob Storage (account furpstore; written nightly by loader/sitemap.py) but search engines
must only ever see furp.org URLs: this route reads the blob with the server's managed identity and returns the bytes
itself. The blob address never appears in any sitemap, header or redirect. nginx caches each file for an hour per server
(deploy/nginx/furp.org, zone np_sitemap), so a crawler's request is normally answered without reaching this code.
SITEMAP_DIR=<folder> reads local files instead (dev tests).
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response

router = APIRouter()
log = logging.getLogger("np.sitemapserve")
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}\.xml(\.gz)?$")
_cc = None
STATIC_FALLBACK = Path(__file__).resolve().parent.parent / "static" / "sitemap.xml"


def _container():
    global _cc
    if _cc is None:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
        from azure.storage.blob import ContainerClient
        cred = DefaultAzureCredential() if os.environ.get("BLOB_USE_DEFAULT_CREDENTIAL") else ManagedIdentityCredential()
        _cc = ContainerClient(os.environ.get("SITEMAP_ACCOUNT_URL", "https://furpstore.blob.core.windows.net"),
                              os.environ.get("SITEMAP_CONTAINER", "sitemaps"), credential=cred)
    return _cc


def _fetch(name: str) -> bytes | None:
    d = os.environ.get("SITEMAP_DIR")
    if d:
        try:
            return (Path(d) / name).read_bytes()
        except OSError:
            return None
    from azure.core.exceptions import ResourceNotFoundError
    try:
        return _container().download_blob(name).readall()
    except ResourceNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - storage unreachable: the caller falls back / 503s; never a stack trace to a crawler
        log.exception("sitemap blob read")
        raise


def _serve(name: str) -> Response:
    if not NAME.match(name):
        return Response("Not found", status_code=404)
    try:
        data = _fetch(name)
    except Exception:  # noqa: BLE001
        if name == "sitemap.xml" and STATIC_FALLBACK.exists():
            return FileResponse(STATIC_FALLBACK, media_type="application/xml", headers={"Cache-Control": "public, max-age=300"})
        return Response("Temporarily unavailable", status_code=503, headers={"Retry-After": "300", "Cache-Control": "no-store"})
    if data is None:
        return Response("Not found", status_code=404, headers={"Cache-Control": "public, max-age=60"})
    gz = name.endswith(".gz")
    return Response(data, media_type="application/gzip" if gz else "application/xml",
                    headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"})


@router.get("/sitemap.xml")
def sitemap_index():
    return _serve("sitemap.xml")


@router.get("/sitemaps/{name}")
def sitemap_file(name: str):
    return _serve(name)
