"""Email the owner a short data-queue status through Postmark (owner, 2026-12-16).

Usage: set -a; . ./.env; set +a; .venv/bin/python -I scripts/queue_email.py "<subject after 'FURP data queue: '>" "<body>"
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import mailer  # noqa: E402

if __name__ == "__main__":
    ok = mailer.send({"From": mailer.address("reports", "FURP"), "To": "mfolenick@gmail.com",
                      "Subject": "FURP data queue: " + sys.argv[1], "TextBody": sys.argv[2], "MessageStream": "outbound"})
    print("sent" if ok else "NOT SENT")
    sys.exit(0 if ok else 1)
