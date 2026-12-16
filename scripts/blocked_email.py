"""Email the owner a "FURP blocked: <dataset>" note through Postmark (owner, 2026-12-16 data queue, rule 3).

Usage: .venv/bin/python -I scripts/blocked_email.py "<dataset>" "<what is needed and why>" "<direct URL>"
Runs where POSTMARK_SERVER_TOKEN is in .env (set -a; . ./.env; set +a first). One line is appended to docs/blocked-queue.md."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import mailer  # noqa: E402

OWNER = "mfolenick@gmail.com"


def main(dataset: str, needed: str, url: str) -> int:
    body = (f"FURP is blocked on: {dataset}\n\nWhat is needed:\n{needed}\n\nDirect URL:\n{url}\n\n"
            "Everything else in the queue continues. Reply to this email when it is sorted out and I will come back to it.\n")
    ok = mailer.send({"From": mailer.address("reports", "FURP"), "To": OWNER, "Subject": f"FURP blocked: {dataset}", "TextBody": body,
                      "MessageStream": "outbound"})
    print("sent" if ok else "NOT SENT (check POSTMARK_SERVER_TOKEN / sender)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:4]))
