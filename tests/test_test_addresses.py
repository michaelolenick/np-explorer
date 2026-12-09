import re

from app.reporters import TEST_EMAIL_RX


def test_test_addresses_are_recognised_and_real_ones_are_not():
    rx = re.compile(TEST_EMAIL_RX, re.I)
    for a in ("test-123@example.com", "reader@example.com", "signup-test@furp.org", "furp.test@gmail.com", "e2e-1@furp.org", "TEST_a@x.org"):
        assert rx.search(a), a
    for a in ("mfolenick@gmail.com", "mike@newsx.media", "testimonials@acme.org", "tester@gmail.com", "contest@furp.org"):
        assert not rx.search(a), a
