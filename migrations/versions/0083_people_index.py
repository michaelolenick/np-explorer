"""People index (app/who.py, loader/people_index.py): the name-key SQL functions and the person_index tables.

Revision ID: 0083
Revises: 0082
Create Date: 2026-11-29
"""

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None

FUNCS = r"""
-- Name keys for the people index (loader/people_index.py). Pure SQL, immutable, so the load and the search agree.
-- pk_clean: lower ascii words only, titles/suffixes removed.
CREATE OR REPLACE FUNCTION pk_ascii(t text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT translate(lower(coalesce(t,'')),
    'àáâãäåāăąçćčďđèéêëēęěğìíîïīıłñńňòóôõöøōőšśşßťùúûüūůűųýÿžźżё',
    'aaaaaaaaacccddeeeeeeegiiiiiilnnnoooooooosssstuuuuuuuuyyzzzе') $$;

-- pk_parts: {first, last, middle} from "LAST, FIRST M" or "First M Last [Jr]". plpgsql: ~10x faster than a CTE chain.
CREATE OR REPLACE FUNCTION pk_parts(raw text) RETURNS text[] LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE s text; lp text := ''; w text[]; n int; i int := 1; j int; mid text := '';
BEGIN
  s := pk_ascii(raw);
  IF position('(' IN s) > 0 THEN s := regexp_replace(s, '\(.*?\)', ' ', 'g'); END IF;
  IF position(',' IN s) > 0 THEN lp := split_part(s, ',', 1); s := substr(s, position(',' IN s) + 1); END IF;
  w := string_to_array(btrim(regexp_replace(s, '[^a-z]+', ' ', 'g')), ' ');
  IF lp <> '' THEN
    lp := regexp_replace(lp, '[^a-z]+', '', 'g');
    n := coalesce(array_length(w, 1), 0);
    WHILE i <= n AND w[i] IN ('mr','mrs','ms','dr','prof','hon','rev','sir') LOOP i := i + 1; END LOOP;
    j := n;
    WHILE j > i AND w[j] IN ('jr','sr','ii','iii','iv','md','phd','esq','mba','cpa','dds','do','rn') LOOP j := j - 1; END LOOP;
    IF i <= n THEN
      IF j > i THEN mid := array_to_string(w[i+1:j], ' '); END IF;
      RETURN ARRAY[w[i], lp, mid];
    END IF;
    RETURN ARRAY['', lp, ''];
  END IF;
  n := coalesce(array_length(w, 1), 0);
  WHILE i <= n AND w[i] IN ('mr','mrs','ms','dr','prof','hon','rev','sir') LOOP i := i + 1; END LOOP;
  j := n;
  WHILE j > i AND w[j] IN ('jr','sr','ii','iii','iv','md','phd','esq','mba','cpa','dds','do','rn') LOOP j := j - 1; END LOOP;
  IF j - i + 1 >= 2 THEN
    IF j - i >= 2 THEN mid := array_to_string(w[i+1:j-1], ' '); END IF;
    RETURN ARRAY[w[i], w[j], mid];
  END IF;
  RETURN ARRAY[coalesce(w[i], ''), '', ''];
END $$;

-- pk_skey: surname key. Folds transliteration variants: Dokuchaev / Dokuchayev / Dokuchaiev / Dokuchaeva -> one key.
CREATE OR REPLACE FUNCTION pk_skey(l text) RETURNS text LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE x text;
BEGIN
  x := regexp_replace(pk_ascii(l), '[^a-z]', '', 'g');
  x := regexp_replace(x, '([aeiou])[yij]([aeiou])', '\1\2', 'g');
  x := replace(replace(replace(x, 'tsch', 'ch'), 'tch', 'ch'), 'kh', 'h');
  x := replace(x, 'ck', 'k');
  x := regexp_replace(x, '(ev|ov|eff|off|ow|ew)a?$', 'ov');
  x := regexp_replace(x, '(ie|y)$', 'i');
  RETURN regexp_replace(x, '(.)\1+', '\1', 'g');
END $$;

"""


def upgrade() -> None:
    conn = op.get_bind()
    # one statement per function: psycopg runs a single command at a time
    import re
    for stmt in re.split(r"(?m)^(?=CREATE OR REPLACE FUNCTION)", FUNCS):
        if stmt.strip().startswith("CREATE"):
            conn.exec_driver_sql(stmt.strip().replace("%", "%%"))
    op.execute("""CREATE TABLE IF NOT EXISTS person_index (
      id bigserial, src text NOT NULL, ref text, name text NOT NULL, first text, last text, mid text, sk text NOT NULL,
      org text, org_key text, role text, state text, city text, addr_key text, birth int, y1 int, y2 int,
      amount numeric, rank smallint)""")
    op.execute("CREATE TABLE IF NOT EXISTS person_index_sources (src text PRIMARY KEY, n bigint, seconds int, built timestamptz DEFAULT now())")
    op.execute("CREATE INDEX IF NOT EXISTS person_index_sk ON person_index (sk, first)")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS person_index_id ON person_index (id)")
    op.execute("CREATE INDEX IF NOT EXISTS person_index_org ON person_index (org_key) WHERE org_key IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS person_index_addr ON person_index (addr_key) WHERE addr_key IS NOT NULL AND addr_key <> '|'")


def downgrade() -> None:
    pass        # the index is rebuilt by loader.people_index; nothing here is dropped
