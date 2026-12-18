"""Fixture for every test that creates an email subscriber (owner, 2026-12-18): the address is unsubscribed and deleted afterwards,
with its events and sends, whether the test passed or failed. Only rows tagged is_test are ever deleted (app.reporters.delete_test_subscribers),
so a real subscriber can never be removed by a test. Use:  from signup_cleanup import sub_cleanup  # noqa: F401

    def test_x(sub_cleanup):
        email = sub_cleanup("test-abc@example.com")      # registers the address; returns the first one
"""
import pytest


@pytest.fixture
def sub_cleanup():
    emails: list[str] = []

    def track(*addrs: str) -> str:
        emails.extend(addrs)
        return addrs[0]

    yield track
    from app import db, reporters
    db.pool.open(wait=False)
    reporters.delete_test_subscribers(emails)
