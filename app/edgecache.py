"""Cache-Control for Cloudflare's edge (owner, 2026-12-14: bots were hammering the origin; Cloudflare's hit rate was 0.26%).

Outermost middleware, so it sees the final headers of every response:
- A public page (GET or HEAD, no session cookie, a 200 or a redirect, no cookie being set) gets
  `Cache-Control: public, max-age=300, s-maxage=86400` and no Set-Cookie. Two passive cookies would stop Cloudflare caching it, so they are
  dropped here and set by static/site.js instead: ssv (the analytics visitor id) and furp_chat (the "viewed ..." chat context).
- Everything else gets `Cache-Control: private, no-store`: any non-GET, any path in DYNAMIC, any page that itself says no-store
  (2026-12-23: the connector sign-in pages were stored by browsers and Cloudflare, so sign-in looped), any request carrying a session cookie
  (furp_session, furp_admin, furp_oauth_state), and any response that still sets a cookie of its own (a chosen sort order, a saved view).
- Left alone: /static, the sitemaps (app/sitemapserve.py sets its own), robots.txt and the llms files.
`X-Accel-Expires` keeps nginx's own 15-minute page cache at 15 minutes (nginx would otherwise follow max-age=300; it is not sent to clients).
Cloudflare needs one Cache Rule too: bypass the cache when the request cookie contains furp_session or furp_admin.
"""

from __future__ import annotations

PUBLIC = b"public, max-age=300, s-maxage=86400"
PRIVATE = b"private, no-store"
# Pages that must be fresh within 15 minutes (owner, 2026-12-28). "private" keeps them out of Cloudflare, which would rewrite the browser
# time of anything it stores to 4 hours; both are cheap to build.
SHORT = b"private, max-age=900"
SHORT_PATHS = ("/police/feed.json", "/the-wire")
# The front page snapshot (app/homesnap.py marks its response with this header): a short edge TTL, then stale-while-revalidate.
HOME_MARK = b"x-np-home-snapshot"
HOME = b"public, max-age=60, s-maxage=300, stale-while-revalidate=600, stale-if-error=86400"
SESSION_COOKIES = ("furp_session", "furp_admin", "furp_oauth_state")
PASSIVE_COOKIES = ("ssv", "furp_chat")          # set by site.js on public pages instead
SKIP = ("/static/", "/sitemap", "/robots.txt", "/llms", "/favicon", "/apple-touch-icon")
DYNAMIC = ("/admin", "/auth", "/oauth", "/account", "/token", "/register", "/revoke", "/.well-known/oauth-protected-resource",
           "/.well-known/oauth-authorization-server", "/login", "/logout", "/signup", "/me", "/space", "/unsubscribe", "/opt-out", "/get-ideas", "/contact",
           "/comments", "/contribute", "/records-request", "/donate", "/support", "/stripe", "/search", "/ask", "/chat", "/explain",
           "/deep", "/linkedin", "/nearby", "/topics", "/more", "/api", "/mcp", "/segments", "/developers",
           # added by us: pages whose content depends on a cookie or a signed-in owner, and beacons
           "/categories", "/brain", "/e", "/s1", "/docs", "/openapi.json")


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/") or (prefix.endswith("/") and path.startswith(prefix))


def is_dynamic(path: str) -> bool:
    return path == "/" or any(_under(path, p) for p in DYNAMIC)


def _cookie_names(headers) -> set[str]:
    out: set[str] = set()
    for k, v in headers:
        if k == b"cookie":
            for part in v.decode("latin-1").split(";"):
                out.add(part.split("=", 1)[0].strip())
    return out


class EdgeCache:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if any(path.startswith(p) for p in SKIP):
            return await self.app(scope, receive, send)
        private = scope["method"] not in ("GET", "HEAD") or is_dynamic(path) \
            or any(c in SESSION_COOKIES for c in _cookie_names(scope["headers"]))

        home_ok = path == "/" and scope["method"] in ("GET", "HEAD") and not scope.get("query_string") \
            and not any(c in SESSION_COOKIES for c in _cookie_names(scope["headers"]))

        async def wrapped(message):
            if message["type"] != "http.response.start":
                return await send(message)
            status = message["status"]
            base = [(k, v) for k, v in message["headers"] if k not in (b"cache-control", b"x-accel-expires")]
            if any(k == HOME_MARK for k, _ in base):          # the pre-rendered front page: only ever sent to an anonymous plain GET
                base = [(k, v) for k, v in base if k != HOME_MARK]
                if home_ok and status == 200:
                    return await send({**message, "headers": base + [(b"cache-control", HOME)]})
                return await send({**message, "headers": base + [(b"cache-control", PRIVATE)]})
            own = next((v for k, v in message["headers"] if k == b"cache-control"), b"")
            if not private and b"no-store" not in own:
                stripped = [(k, v) for k, v in base
                            if not (k == b"set-cookie" and v.split(b"=", 1)[0].strip().decode("latin-1") in PASSIVE_COOKIES)]
                if status in (200, 301, 308) and not any(k == b"set-cookie" for k, _ in stripped):
                    if path in SHORT_PATHS:
                        return await send({**message, "headers": stripped + [(b"cache-control", SHORT), (b"x-accel-expires", b"0")]})
                    return await send({**message, "headers": stripped + [(b"cache-control", PUBLIC), (b"x-accel-expires", b"900")]})
            keep = own if b"no-store" in own else PRIVATE          # a page that already says no-store keeps its own header
            await send({**message, "headers": base + [(b"cache-control", keep)]})

        await self.app(scope, receive, wrapped)
