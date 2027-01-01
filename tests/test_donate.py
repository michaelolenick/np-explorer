from fastapi.testclient import TestClient

from app import config, main

c = TestClient(main.app)


def test_footer_has_the_nonprofit_line_and_donate_link_on_every_kind_of_page():
    for path in ["/", "/about", "/privacy", "/support", "/boards", "/donate"]:
        t = c.get(path).text
        assert config.NONPROFIT_LINE in t and '<a href="' + config.DONATE_PAYMENT_LINK + '" rel="noopener">Donate to support public records!</a>' in t, path


def test_wording_lives_in_one_config_value():
    assert "501(c)(3)" in config.NONPROFIT_LINE and "43-3249194" in config.DONATE_TAX_TEXT
    assert "pending" not in config.NONPROFIT_LINE + config.DONATE_TAX_TEXT


def test_donate_page_has_the_email_and_tax_text():
    t = c.get("/donate").text
    assert "mfolenick@furp.org" in t and "tax-deductible to the extent allowed by law" in t
