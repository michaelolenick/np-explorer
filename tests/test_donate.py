from fastapi.testclient import TestClient

from app import config, main

c = TestClient(main.app)


def test_footer_has_the_nonprofit_line_and_donate_link_on_every_kind_of_page():
    for path in ["/", "/about", "/privacy", "/support", "/boards", "/donate"]:
        t = c.get(path).text
        assert config.NONPROFIT_LINE in t and '<a href="/donate">Donate to support public records!</a>' in t, path


def test_wording_lives_in_one_config_value():
    assert "501(c)(3)" in config.NONPROFIT_LINE and "43-3249194" in config.DONATE_TAX_TEXT
    assert "pending" not in config.NONPROFIT_LINE + config.DONATE_TAX_TEXT


def test_donate_page_placeholder_then_live_link(monkeypatch):
    monkeypatch.setattr(main, "DONATE_PAYMENT_LINK", "")
    t = c.get("/donate").text
    assert "PLACEHOLDER" in t and "mfolenick@furp.org" in t and "tax-deductible to the extent allowed by law" in t
    monkeypatch.setattr(main, "DONATE_PAYMENT_LINK", "https://buy.stripe.com/test_abc")
    t = c.get("/donate").text
    assert 'href="https://buy.stripe.com/test_abc"' in t and "PLACEHOLDER" not in t
