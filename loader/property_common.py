"""Property records and LLC unmasking: shared schema and deterministic name helpers (owner, 2026-12-10).

Schema `property`. Every row keeps its source URL and retrieval time. Matching is deterministic only (normalized names,
addresses, registered agents, parcel IDs); fuzzy candidates go to property.candidates for later, AI stays paused.
"""
from __future__ import annotations

import re

DDL = """
CREATE SCHEMA IF NOT EXISTS property;
CREATE TABLE IF NOT EXISTS property.transfers (
    id bigserial PRIMARY KEY, source text NOT NULL, county text NOT NULL, state text NOT NULL,
    parcel_id text NOT NULL, sale_date date, price numeric, deed_no text NOT NULL DEFAULT '', deed_date date, ptype text,
    site_address text, site_city text, site_zip text,
    grantor text, grantor_norm text, grantor_addr text,
    grantee text, grantee_norm text, grantee_addr text, grantee_kind text,
    acres numeric, source_url text NOT NULL, retrieved_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, parcel_id, deed_no, sale_date));
CREATE INDEX IF NOT EXISTS property_tr_grantee ON property.transfers (grantee_norm);
CREATE INDEX IF NOT EXISTS property_tr_grantor ON property.transfers (grantor_norm);
CREATE INDEX IF NOT EXISTS property_tr_parcel ON property.transfers (county, parcel_id);
CREATE TABLE IF NOT EXISTS property.parcels (
    source text NOT NULL, county text NOT NULL, state text NOT NULL, parcel_id text NOT NULL,
    owner text, owner_norm text, owner_addr text, site_address text, site_city text, acres numeric, land_use text,
    source_url text NOT NULL, retrieved_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (source, parcel_id));
CREATE INDEX IF NOT EXISTS property_parcels_owner ON property.parcels (owner_norm);
CREATE TABLE IF NOT EXISTS property.candidates (
    id bigserial PRIMARY KEY, kind text NOT NULL, a text NOT NULL, b text NOT NULL, reason text, score real,
    status text NOT NULL DEFAULT 'queued', created timestamptz NOT NULL DEFAULT now(), UNIQUE (kind, a, b));
"""


def norm(name):
    """Upper-case, & -> AND, punctuation dropped, spaces collapsed. Suffixes kept (LLC vs INC matter)."""
    s = (name or "").upper().replace("&", " AND ")
    s = re.sub(r"[^A-Z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def kind_of(name):
    """llc | corp | lp | trust | gov | person_or_other, from the legal suffix only."""
    s = " " + norm(name) + " "
    if re.search(r" (LLC|L L C|LLLP|PLLC) ", s): return "llc"
    if re.search(r" (LP|L P|LLP|PARTNERSHIP) ", s): return "lp"
    if re.search(r" (INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED) ", s): return "corp"
    if re.search(r" (TRUST|TR|TRUSTEE|TRUSTEES) ", s): return "trust"
    if re.search(r" (CITY OF|COUNTY OF|STATE OF|UNITED STATES|DISTRICT|SCHOOL|AUTHORITY) ", s): return "gov"
    return "person_or_other"


_ABBR = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD", "LANE": "LN", "COURT": "CT", "PARKWAY": "PKWY",
         "SUITE": "STE", "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W", "HIGHWAY": "HWY", "PLACE": "PL", "CIRCLE": "CIR", "FLOOR": "FL"}


def addr_norm(*parts):
    """Deterministic address key: upper, punctuation dropped, common street words abbreviated, ZIP5 kept. Suite words stay."""
    s = norm(" ".join(str(p) for p in parts if p))
    s = " ".join(_ABBR.get(w, w) for w in s.split())
    return re.sub(r"\b(\d{5})(?: \d{4}|\d{4})\b", r"\1", s)


ENTITY_DDL = """
CREATE TABLE IF NOT EXISTS property.entities (
    state text NOT NULL, entity_id text NOT NULL, name text NOT NULL, name_norm text NOT NULL, kind text, etype text, status text, formed date,
    principal_addr text, principal_addr_norm text, agent text, agent_norm text, agent_addr text, agent_addr_norm text,
    source text NOT NULL, source_url text NOT NULL, retrieved_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (state, entity_id));
CREATE INDEX IF NOT EXISTS property_ent_name ON property.entities (name_norm);
CREATE INDEX IF NOT EXISTS property_ent_agent ON property.entities (agent_norm) WHERE agent_norm <> '';
CREATE INDEX IF NOT EXISTS property_ent_agent_addr ON property.entities (agent_addr_norm) WHERE agent_addr_norm <> '';
CREATE INDEX IF NOT EXISTS property_ent_princ ON property.entities (principal_addr_norm) WHERE principal_addr_norm <> '';
CREATE TABLE IF NOT EXISTS property.entity_roles (
    state text NOT NULL, entity_id text NOT NULL, role text NOT NULL, person text, person_norm text, addr text, addr_norm text,
    source_url text NOT NULL, retrieved_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS property_roles_ent ON property.entity_roles (state, entity_id);
CREATE INDEX IF NOT EXISTS property_roles_person ON property.entity_roles (person_norm);
"""
