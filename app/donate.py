"""The monthly choices on /donate (owner, 2026-12-23): $3, $5, $10 or any amount, including $0.

Never negative. $0 means "no thanks": a thank-you, and no call to Stripe. Under Stripe's $0.50 minimum: a short
message. Payments are taken only once the owner switches them on (setting "donate_checkout" = "on" at /admin/mcp).
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app import mcp_store as store, support
from app.config import DONATE_EMAIL, DONATE_PAYMENT_LINK, DONATE_TAX_TEXT

router = APIRouter()
log = logging.getLogger("np.donate")

MONTHLY = (3, 5, 10)
STRIPE_MIN_CENTS = 50
AMOUNT = re.compile(r"^\d{1,7}(\.\d{1,2})?$")


def parse_amount(text: str) -> tuple[int | None, str | None]:
    """(cents, None) or (None, why not)."""
    t = (text or "").strip().replace("$", "").replace(",", "")
    if t.startswith(("-", "−", "(")):
        return None, "An amount can't be negative. Enter 0 or more."
    if not AMOUNT.match(t):
        return None, "Enter an amount in dollars, such as 5 or 7.50. Zero is fine."
    cents = int(Decimal(t) * 100)
    if 0 < cents < STRIPE_MIN_CENTS:
        return None, "Card payments start at $0.50. Enter 0.50 or more, or 0 for no thanks."
    if cents > support.OTHER_MAX:
        return None, f"That's very generous. For gifts above {support.dollars(support.OTHER_MAX)}, email {DONATE_EMAIL}."
    return cents, None


def page(request: Request, status: int = 200, **ctx):
    from app.main import render
    return render(request, "donate.html", status_code=status, link=DONATE_PAYMENT_LINK, tax_text=DONATE_TAX_TEXT,
                  email=DONATE_EMAIL, monthly=MONTHLY, **ctx)


@router.post("/donate", include_in_schema=False)
async def donate_monthly(request: Request):
    form = {k: v[0] for k, v in parse_qs((await request.body())[:2000].decode("utf-8", "replace")).items()}
    cents, problem = parse_amount(form.get("amount") or form.get("other", ""))
    if problem:
        return page(request, message=problem)
    if cents == 0:
        return page(request, message="No thanks needed from you: thank you for using FURP. Everything stays free.")
    if store.text_setting("donate_checkout") != "on" or not support.enabled():
        return page(request, message=f"Thank you. Card payments aren't switched on here yet; email {DONATE_EMAIL} and we'll take it from there.")
    ip = request.client.host if request.client else "unknown"
    if store.over(f"donate:{ip}", 3600, 20):
        return page(request, message="Too many tries just now. Please try again later.")
    try:
        url = support.checkout_url("monthly", cents, other=True)
    except Exception:  # noqa: BLE001
        log.exception("donate checkout")
        return page(request, message="The payment page didn't answer. Please try again in a few minutes.")
    return RedirectResponse(url, status_code=303)
