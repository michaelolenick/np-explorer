"""The Support page: one Donate button to the Stripe Payment Link, the sponsor section, and no payment code on our side."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_every_donate_and_support_button_opens_the_choice_page():
    """Owner, 2027-01-01: the menu, the footer, the front page and emails open /support, where people choose one-time or monthly."""
    from starlette.testclient import TestClient

    from app import config, main
    link = config.DONATE_PAYMENT_LINK
    assert link == "https://donate.stripe.com/bJe8wR4I12NYcLHdL16sw00"
    c = TestClient(main.app)
    for path in ("/", "/about", "/support", "/donate", "/no-such-page"):
        html = c.get(path).text
        assert '<a href="/support" class="nav-support' in html, path
        assert '<a href="/support">Donate to support public records!</a>' in html, path
    page = c.get("/support").text               # $10, $25, $50, $100 arrive filled in (in cents); Other amount opens the plain link
    for a in (10, 25, 50, 100):
        assert f'<a class="donate-btn" href="{link}?prefilled_amount={a * 100}" rel="noopener">${a}</a>' in page, a
    assert f'<a class="donate-btn" href="{link}" rel="noopener">Other amount</a>' in page
    assert f'<a class="donate-btn" href="{link}" rel="noopener">Donate</a>' in c.get("/donate").text
    for path in ("/support", "/donate"):
        html = c.get(path).text
        assert "FURP Inc. is a 501(c)(3) tax-exempt nonprofit organization" in html and "PLACEHOLDER" not in html, path


def test_monthly_or_one_time_is_a_choice():
    """Owner, 2027-01-01: /support and /donate offer monthly gifts (one Payment Link per amount) next to the one-time buttons."""
    from starlette.testclient import TestClient

    from app import config, main
    assert (3, "https://donate.stripe.com/4gM6oJ0rLdsC9zv8qH6sw01") in config.DONATE_MONTHLY_LINKS
    assert (5, "https://donate.stripe.com/dRmcN72zTbku4fb4ar6sw02") in config.DONATE_MONTHLY_LINKS
    assert (10, "https://buy.stripe.com/eVq14p0rL74e3b7dL16sw03") in config.DONATE_MONTHLY_LINKS
    c = TestClient(main.app)
    for path in ("/support", "/donate"):
        html = c.get(path).text
        assert "<h3>Monthly</h3>" in html and "<h3>One time</h3>" in html, path
        for a, url in config.DONATE_MONTHLY_LINKS:
            assert f'<a class="donate-btn" href="{url}" rel="noopener">${a} a month</a>' in html, path


def test_no_stripe_keys_or_payment_code_are_left():
    from starlette.testclient import TestClient

    from app import main
    c = TestClient(main.app)
    for path in ("/stripe/webhook", "/support/checkout", "/donate"):
        assert c.post(path, data={"amount": "5"}).status_code in (404, 405), path
    for f in list((ROOT / "app").glob("*.py")) + [ROOT / "requirements.txt"]:
        text = f.read_text()
        assert "STRIPE_" not in text and "import stripe" not in text and "stripe==" not in text, f.name


def test_thanks_page_says_thank_you():
    from starlette.testclient import TestClient

    from app import main
    html = TestClient(main.app).get("/support/thanks").text
    assert "We thank you for your donation. You&#39;ve helped shine sunlight in a corner that&#39;s been too dark for too long." in html \
        or "We thank you for your donation. You've helped shine sunlight in a corner that's been too dark for too long." in html


def test_footer_links_to_sponsor_section():
    from fastapi.testclient import TestClient
    from app import main
    client = TestClient(main.app)
    page = client.get("/about").text
    assert "Thank you to <a href=\"https://www.microsoft.com/en-us/startups\"" in page and "Microsoft for Startups</a> for the generous funding that makes FURP.org possible." in page
    assert ("stel" + "vio") not in page.lower() and ("brads" + "davidson") not in page.lower() and "FURP stands for Find UR People." in page and "FURP: Find UR People" in page
    assert '<br><a href="/support#sponsor">We&rsquo;d love to hear from you.</a>' in page     # owner, 2026-11-06: just the invitation
    assert "Want to support open data" not in page
    home = client.get("/").text
    footer = home[home.index('<footer class="home-footer">'):]
    assert footer.index('class="footer-sister"') < footer.index("Thank you to")        # the sister-site line comes first
    line = footer[footer.index('class="footer-sister"'):].split("</p>")[0]
    assert 'Also see our cousin site, <a href="https://vstrat.ai/' in line and "vstrat.ai</a>" in line and "competitors" not in line and "sister site" not in line
    support = client.get("/support").text
    assert 'id="sponsor"' in support and "never affects the data, search results" in support
    form = client.get("/contact?topic=Sponsorship%2C+bulk+data+or+API+access").text
    assert "<option selected>Sponsorship, bulk data or API access</option>" in form


def test_sponsor_links_tracked_and_tagged():
    from fastapi.testclient import TestClient
    from app import analytics, main
    page = TestClient(main.app).get("/about").text
    assert 'href="https://www.microsoft.com/en-us/startups"' in page and 'data-sponsor="microsoft_startups"' in page
    assert "sponsor_click" in analytics.BEACON_EVENTS
    js = (main.ROOT / "static" / "nav.js").read_text()
    assert 'gtag("event", "sponsor_click"' in js and 'sendBeacon("/e", "sponsor_click")' in js


def test_owner_updates_go_out_together(monkeypatch):
    from app import mailer
    import inspect
    src = inspect.getsource(mailer.send_digest)
    assert "owner_notices" in src and "report_subject" in src


def test_support_page_is_never_pre_rendered():
    # The served page must come from the app (its Donate button must match the running settings), not a static copy without them.
    src = (__import__("pathlib").Path(__file__).resolve().parent.parent / "scripts" / "render_static.py").read_text()
    pages = src[src.index("PAGES = ["):src.index("]", src.index("PAGES = ["))]
    assert "support.html" not in pages
