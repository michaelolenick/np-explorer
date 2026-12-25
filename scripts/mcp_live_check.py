#!/usr/bin/env python3
"""The live connector, called as Claude calls it (owner, 2026-12-25): search by EIN, the national organization first, SEC companies by name,
former name and ticker, donors, and the officers-and-insiders question.

    PYTHONPATH=. .venv/bin/python scripts/mcp_live_check.py [--show]     # needs .env; exit 1 on any failure

It signs in the way scripts/oauth_e2e.py does: a throwaway account in the database, removed at the end."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import oauth_e2e as o  # noqa: E402

FIRST = {"530196605": "530196605", "53-0196605": "530196605", "American Red Cross": "530196605", "United Way": "131635294", "YMCA": "363258696",
         "Salvation Army": "222406433", "Goodwill": "530196517"}
NAKA = "1946573"


def main() -> int:
    from app import db
    db.pool.open(wait=True)
    show, me, send, failed, n = "--show" in sys.argv, o.Account(db), o.Live(), 0, 0

    def call(tool: str, **args) -> dict:
        code, _, body = send("POST", o.RESOURCE, js={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}, bearer=token)
        assert code == 200, (code, body[:200])
        res = json.loads(body)["result"]
        assert not res["isError"], res["content"][0]["text"][:300]
        return res["structuredContent"]

    def check(name: str, fn) -> None:
        nonlocal failed, n
        n += 1
        try:
            print("ok    ", name, "->", fn())
        except Exception as ex:  # noqa: BLE001
            failed += 1
            print("FAILED", name, "->", type(ex).__name__, str(ex)[:300])

    def org(q, want):
        rows = call("search", query=q, type="organizations")["organizations"]
        if show:
            for r in rows[:5]:
                print("         ", r["ein"], r["name"], "|", r.get("city"), r.get("state"))
        assert rows[0]["ein"].replace("-", "") == want, rows[0]
        return rows[0]["name"] + " " + rows[0]["url"]

    def company(tool, q):
        got = call("search", query=q)["sec"] if tool == "search" else call("search_dataset", dataset="insider-trades", query=q)["results"]
        c = got["companies"][0]
        assert c["cik"] == NAKA and c["insiders"] and c["filings"], c["name"]
        return f"{c['name']} {c['url']}, {len(c['insiders'])} insiders, {len(c['filings'])} filings"

    def donor(key):
        d = call("get_entity", kind="fec_donor", key=key)
        assert d["key"] == "78749:andrew yashchuk" and len(d["contributions"]) >= 6
        return f"{d['name']}, {len(d['contributions'])} contributions, {d['total']}, {d['url']}"

    def donor_search(q):
        d = next(x for x in call("search_dataset", dataset="politics", query=q)["results"]["donors"] if x["key"] == "78749:andrew yashchuk")
        return d["name"] + " key " + d["key"]

    def asked(q):
        a = call("ask", question=q)
        assert a["company"]["cik"] == NAKA and len(a["rows"]) > 5, a
        return f"{a['company']['name']}: {len(a['rows'])} insiders"

    try:
        redirect = o.CLIENTS["Claude"]
        token = o.round_trip(send, me.sign_in, o.register(send, "Claude"), redirect, "check")["access_token"]
        for q, want in FIRST.items():
            check(f"search({q!r})", lambda q=q, want=want: org(q, want))
        for q in ("Nakamoto", "Nakamoto Inc", "KindlyMD", "NAKA"):
            for tool in ("search", "search_dataset"):
                check(f"{tool}({q!r})", lambda q=q, tool=tool: company(tool, q))
        for q in ("Yashchuk", "Andrew Yashchuk"):
            check(f"search_dataset(politics, {q!r})", lambda q=q: donor_search(q))
        for k in ("78749:andrew yashchuk", "Andrew Yashchuk"):
            check(f"get_entity(fec_donor, {k!r})", lambda k=k: donor(k))
        for q in ("Who are the officers, directors and insiders of Nakamoto Inc in SEC filings?", "Who are the insiders of KindlyMD?"):
            check(f"ask({q!r})", lambda q=q: asked(q))
    finally:
        me.close()
    print(f"{n - failed} of {n} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
