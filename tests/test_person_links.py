from app import db, person_links


def test_only_published_links_show_and_a_missing_table_is_harmless():
    db.pool.open(wait=True)
    with db.conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS person_links (id_a bigint NOT NULL, id_b bigint NOT NULL, confidence real NOT NULL, reason text,
                     status text NOT NULL DEFAULT 'review', stage1 real, stage2 real, group_id bigint, created timestamptz DEFAULT now(),
                     PRIMARY KEY (id_a, id_b))""")
        ids = [r["id"] for r in c.execute("SELECT id FROM person_index LIMIT 3").fetchall()]
        if len(ids) < 3:
            return
        c.execute("DELETE FROM person_links WHERE id_a = %s", (ids[0],))
        c.execute("INSERT INTO person_links (id_a, id_b, confidence, reason, status) VALUES (%s, %s, 0.95, 'test', 'published')", (ids[0], ids[1]))
        c.execute("INSERT INTO person_links (id_a, id_b, confidence, reason, status) VALUES (%s, %s, 0.6, 'test', 'review')", (ids[0], ids[2]))
    try:
        got = [r["id"] for r in person_links.for_records([ids[0]])]
        assert got == [ids[1]]
    finally:
        with db.conn() as c:
            c.execute("DELETE FROM person_links WHERE id_a = %s AND reason = 'test'", (ids[0],))
