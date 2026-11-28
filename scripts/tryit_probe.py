import re, sys
from starlette.testclient import TestClient
from app import db, main
db.pool.open(wait=True)
c = TestClient(main.app, base_url="https://testserver")
from app.tryit_data import EXAMPLES
for cat, q in EXAMPLES:
    try:
        r = c.get("/search", params={"q": q}, follow_redirects=True)
        u = str(r.url).replace("https://testserver", "")[:70]
        t = r.text
        tbl = len(re.findall(r"<tr", t))
        empty = bool(re.search(r"No results|couldn.t find|nothing matched|No matches|no filings", t, re.I))
        print(f"{r.status_code} rows={tbl:3d} empty={int(empty)} {cat:9s} {q[:55]:55s} -> {u}", flush=True)
    except Exception as e:
        print("ERR", q, type(e).__name__, str(e)[:80], flush=True)
