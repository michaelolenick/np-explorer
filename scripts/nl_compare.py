"""Compare two question-reading models on real questions (owner, 2026-12-23).

    python scripts/nl_compare.py 10                 # before switching: 10 real questions from the cache
    python scripts/nl_compare.py report             # cron: once 50 real questions have run on the new model,
                                                    # compare them with the old one and email the owner (once)
"""
from __future__ import annotations

import json
import os
import re
import sys

from app import ask, db, openai_compat

OLD = "openai/gpt-5.4-mini"
NEW = "deepseek/deepseek-v4.1-flash-1214"
FALLBACK = "qwen/qwen4-35b-a3b"
REPORT_AFTER = 50


def payload(question: str) -> dict:
    return {"model": ask.MODEL, "max_tokens": 1000, "system": ask.SYSTEM, "tools": ask.TOOLS,
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            "messages": [{"role": "user", "content": re.sub(r"\s+", " ", question.strip())[:ask.MAX_QUESTION]
                          + ask._hint_text(question)}]}


def read(question: str, model: str) -> tuple[dict, float, int]:
    try:
        r = openai_compat.post(payload(question), 40, use_model=model, via="openrouter")
    except Exception as e:  # noqa: BLE001
        return {"intent": "error", "why": type(e).__name__}, 0.0, 0
    if r.status_code != 200:
        return {"intent": "error", "why": f"HTTP {r.status_code}"}, 0.0, r.status_code
    body = r.json()
    use = next((b for b in body.get("content") or [] if b.get("type") == "tool_use"), None)
    intent = ask.validate(use["name"], use.get("input")) if use else {"intent": "unknown"}
    return intent, float((body.get("usage") or {}).get("cost") or 0), 200


def same(a: dict, b: dict) -> bool:
    def norm(x):
        return {k: str(v).lower().strip() for k, v in x.items() if v not in (None, "", False) and k not in ("limit", "understood", "reason")}
    return norm(a) == norm(b)


def compare(questions: list[str], new_models: list[str]) -> tuple[str, dict]:
    lines, total = [], {OLD: [0.0, 0]} | {m: [0.0, 0] for m in new_models}
    agree = {m: 0 for m in new_models}
    for q in questions:
        old, cost, _ = read(q, OLD)
        total[OLD][0] += cost
        total[OLD][1] += old["intent"] not in ("unknown", "error")
        lines.append(f"Q: {q}\n   {OLD}: {json.dumps(old)}")
        for m in new_models:
            got, cost, _ = read(q, m)
            total[m][0] += cost
            total[m][1] += got["intent"] not in ("unknown", "error")
            agree[m] += same(old, got)
            lines.append(f"   {m}: {'SAME' if same(old, got) else json.dumps(got)}")
    n = len(questions) or 1
    head = [f"{len(questions)} real questions."]
    for m, (cost, read_ok) in total.items():
        head.append(f"{m}: ${cost / n:.6f} per question, understood {read_ok}/{len(questions)}"
                    + (f", same reading as the old model {agree[m]}/{len(questions)}" if m != OLD else " (old model)"))
    return "\n".join(head) + "\n\n" + "\n".join(lines), {"agree": agree, "total": total}


def cached_questions(n: int) -> list[str]:
    """The latest real questions people typed (the cache keeps only fingerprints)."""
    with db.conn() as conn:
        rows = conn.execute("""SELECT q, max(ts) AS t FROM searches WHERE search_type = 'nl' AND ua_class = 'human'
                               AND length(q) > 15 AND q LIKE '%% %% %%' AND ts > now() - interval '30 days'
                               GROUP BY q ORDER BY t DESC LIMIT %s""", (n * 5,)).fetchall()
    return [r["q"] for r in rows if not ask.is_plain_name(r["q"])][:n]


def report() -> None:
    from app import report as mail
    with db.conn() as conn:
        if not conn.execute("SELECT to_regclass('nl_model_log') AS t").fetchone()["t"]:
            return
        conn.execute("CREATE TABLE IF NOT EXISTS nl_model_report (sent timestamptz NOT NULL DEFAULT now())")
        if conn.execute("SELECT 1 FROM nl_model_report").fetchone():
            return
        rows = conn.execute("""SELECT question, min(at) AS first, sum(cost_usd) AS cost, bool_or(used) AS ok,
                                      count(*) AS calls, bool_or(model = %s) AS fell_back
                               FROM nl_model_log WHERE cost_usd IS NOT NULL AND at >= '2026-12-23 17:00+00' GROUP BY question ORDER BY first LIMIT %s""", (FALLBACK, REPORT_AFTER)).fetchall()
    if len(rows) < REPORT_AFTER:
        return
    cost = sum(float(r["cost"] or 0) for r in rows)
    text, _ = compare([r["question"].split("\n")[0] for r in rows], [NEW])
    body = (f"First {REPORT_AFTER} real questions on {NEW} (fallback {FALLBACK}).\n"
            f"Cost in production: ${cost / REPORT_AFTER:.6f} per question, ${cost:.4f} total. "
            f"Fallback used on {sum(r['fell_back'] for r in rows)}; no reading from either on {sum(not r['ok'] for r in rows)}.\n\n"
            "Side by side with the old model (same questions, asked again):\n" + text)
    import html
    pre = '''<pre style="white-space:pre-wrap;font-family:'Courier New',Courier,monospace">'''
    ok, how = mail.send("FURP: question model report (first 50)", body, pre + html.escape(body) + "</pre>")
    if ok:
        with db.conn() as conn:
            conn.execute("INSERT INTO nl_model_report DEFAULT VALUES")
    print(ok, how)


if __name__ == "__main__":
    db.pool.open(wait=True)
    if sys.argv[1:] == ["report"]:
        report()
    else:
        print(compare(cached_questions(int(sys.argv[1]) if sys.argv[1:] else 10), [NEW, FALLBACK])[0])
