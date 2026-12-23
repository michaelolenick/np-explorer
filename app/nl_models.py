"""The model that reads a plain-English question (owner, 2026-12-23): TRANSLATE_MODEL first, TRANSLATE_FALLBACK when it
fails or makes no tool call. Each real question's model, tokens and cost are logged for the owner's report."""
from __future__ import annotations

import logging
import os

import httpx

from app import db, openai_compat

log = logging.getLogger("np.nl")

SCHEMA = """CREATE TABLE IF NOT EXISTS nl_model_log (id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
    question text NOT NULL, model text NOT NULL, input_tokens int, output_tokens int, cost_usd numeric, status int,
    used boolean NOT NULL)"""


def models() -> list[str]:
    from app import ask
    out = [ask.TRANSLATE_MODEL, os.environ.get("TRANSLATE_FALLBACK", "")]
    return [m for i, m in enumerate(out) if m and m not in out[:i]]


def _used_tool(resp) -> bool:
    return resp.status_code == 200 and any(b.get("type") == "tool_use" for b in resp.json().get("content") or [])


def record(question: str, model: str, resp, used: bool) -> None:
    from app import nl_health
    if not nl_health.live():
        return
    try:
        u = (resp.json().get("usage") or {}) if resp is not None else {}
        with db.conn() as conn:
            conn.execute(SCHEMA)
            conn.execute("""INSERT INTO nl_model_log (question, model, input_tokens, output_tokens, cost_usd, status, used)
                            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                         (question[:400], model, u.get("input_tokens"), u.get("output_tokens"), u.get("cost"),
                          getattr(resp, "status_code", 0), used))
    except Exception:  # noqa: BLE001 - logging never breaks a search
        log.warning("nl: model log failed")


def post(payload: dict, timeout: float):
    """The first model's answer that calls a tool; otherwise the last answer (or the last network error)."""
    question = next((m.get("content") for m in payload.get("messages", []) if m.get("role") == "user"), "")
    last, error = None, None
    chain = models()
    for model in chain:
        try:
            last, error = openai_compat.post(payload, timeout, use_model=model, via="openrouter"), None
        except httpx.HTTPError as ex:
            error = ex
            log.warning("nl: %s failed (%s)", model, type(ex).__name__)
            continue
        ok = _used_tool(last)
        record(str(question), model, last, ok)
        if ok:
            return last
    if last is None:
        raise error
    return last
