"""The load queue (owner, 2026-12-27: a load that finds another one running waits in a queue and runs when the lock frees; it never skips).

Every loader lock is taken through wait(): the job adds itself to the load_queue table, and gets the lock when it is free and nobody who asked
earlier is still waiting for it. The locks themselves are what they were (a file lock for scripts/load.py, database advisory locks for the rest), so
a job that dies lets go at once. A waiting job writes the time every few seconds; one that stopped doing so has died and loses its place.
The 8:11 report lists what waited and for how long (app/report.py).

  python -m loader.turn          what runs, what waits, and the waits of the last day
"""
from __future__ import annotations

import atexit
import os
import socket
import sys
import threading
import time

DDL = """CREATE TABLE IF NOT EXISTS load_queue (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, lock text NOT NULL, name text NOT NULL, host text NOT NULL, pid int NOT NULL,
    asked timestamptz NOT NULL DEFAULT now(), got timestamptz, done timestamptz, seen timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS load_queue_open ON load_queue (lock, id) WHERE done IS NULL"""
ALIVE = "seen > now() - interval '3 minutes'"
EVERY = 5                       # seconds between two tries
HOST = socket.gethostname()


def _connect():
    from loader import db
    conn = db.connect()
    conn.autocommit = True
    conn.execute("SET statement_timeout = '30s'")
    return conn


class Place:
    """One job's line in the queue. A database hiccup never stops a load: the line is a record, the lock is what counts."""

    def __init__(self, lock: str, name: str):
        self.lock, self.name, self.id, self.conn, self.over = lock, name, None, None, False
        self.mutex = threading.Lock()                   # the heartbeat thread shares the connection

    def sql(self, query: str, args=()):
        with self.mutex:
            for _ in (0, 1):
                try:
                    if self.conn is None or self.conn.closed:
                        self.conn = _connect()
                    cur = self.conn.execute(query, args)
                    return cur.fetchone() if cur.description else None
                except Exception:  # noqa: BLE001
                    self.conn = None
        return None

    def join(self) -> None:
        if not (self.sql("SELECT to_regclass('load_queue') IS NOT NULL") or (False,))[0]:
            self.sql(DDL)
        row = self.sql("INSERT INTO load_queue (lock, name, host, pid) VALUES (%s, %s, %s, %s) RETURNING id",
                       (self.lock, self.name[:120], HOST, os.getpid()))
        self.id = row[0] if row else None

    def first(self) -> bool:
        """Nobody alive asked for this lock earlier and is still waiting."""
        if self.id is None:
            return True
        self.sql("UPDATE load_queue SET seen = now() WHERE id = %s", (self.id,))
        row = self.sql(f"SELECT NOT EXISTS (SELECT 1 FROM load_queue WHERE lock = %s AND id < %s AND got IS NULL AND done IS NULL AND {ALIVE})",
                       (self.lock, self.id))
        return row is None or row[0]

    def ahead(self) -> str:
        row = self.sql(f"""SELECT string_agg(name, ', ' ORDER BY id) FROM load_queue
                           WHERE lock = %s AND id < %s AND done IS NULL AND {ALIVE}""", (self.lock, self.id or 0))
        return (row and row[0]) or "another load"

    def got(self) -> None:
        self.sql("UPDATE load_queue SET got = now(), seen = now() WHERE id = %s", (self.id,))

    def finish(self) -> None:
        if not self.over:
            self.over = True
            self.sql("UPDATE load_queue SET done = now() WHERE id = %s", (self.id,))
            if self.conn is not None and not self.conn.closed:
                self.conn.close()

    def keep(self, still_held) -> None:
        """Say "still running" every minute until the lock is let go."""
        def beat():
            n = 0
            while not self.over:
                time.sleep(5)
                if not still_held():
                    self.finish()
                elif (n := n + 1) % 12 == 0:
                    self.sql("UPDATE load_queue SET seen = now() WHERE id = %s", (self.id,))
        threading.Thread(target=beat, daemon=True).start()
        atexit.register(self.finish)


def wait(lock: str, name: str, attempt, still_held, *, say=print, sleep=time.sleep, place: Place | None = None):
    """Wait for this job's turn on `lock`. attempt() returns the held lock, or None while another job has it. No time limit."""
    place = place or Place(lock, os.environ.get("NP_STEP") or name)
    place.join()
    t, said = time.monotonic(), False
    try:
        while True:
            held = attempt() if place.first() else None
            if held is not None:
                break
            if not said:
                say(f"{place.name}: waiting in the queue behind {place.ahead()}")
                said = True
            sleep(EVERY)
    except BaseException:
        place.finish()
        raise
    place.got()
    if said:
        say(f"{place.name}: its turn after {(time.monotonic() - t) / 60:.1f} min")
    place.keep(lambda: still_held(held))
    return held


def _span(td) -> str:
    m = int(td.total_seconds() // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def waits(conn, least: str = "1 minute") -> list[str]:
    """One line for each load of the last 24 hours that waited, longest first (the 8:11 report)."""
    rows = conn.execute(f"""SELECT name, coalesce(got, now()) - asked AS waited, got IS NULL AS still FROM load_queue
                            WHERE asked > now() - interval '24 hours' AND coalesce(got, now()) - asked >= %s::interval
                              AND (got IS NOT NULL OR (done IS NULL AND {ALIVE})) ORDER BY 2 DESC""", (least,)).fetchall()
    rows = [tuple(r.values()) if isinstance(r, dict) else r for r in rows]
    return [f"{n}: {'still waiting, ' if still else 'waited '}{_span(w)}{' so far' if still else ', then ran'}" for n, w, still in rows]


def main() -> int:
    conn = _connect()
    conn.execute(DDL)
    for title, where in (("RUNNING", f"got IS NOT NULL AND done IS NULL AND {ALIVE}"), ("WAITING, IN ORDER", f"got IS NULL AND done IS NULL AND {ALIVE}")):
        print(title)
        for lock, name, host, asked, got in conn.execute(f"SELECT lock, name, host, asked, got FROM load_queue WHERE {where} ORDER BY lock, id").fetchall():
            print(f"  {name}  [{lock}]  on {host}, asked {asked:%H:%M:%S}" + (f", started {got:%H:%M:%S}" if got else ""))
    print("WAITED IN THE LAST DAY")
    for line in waits(conn, "5 seconds"):
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
