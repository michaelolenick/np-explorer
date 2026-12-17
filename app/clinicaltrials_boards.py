"""Leaderboards for ClinicalTrials.gov (app/clinicaltrials.py, loader/clinicaltrials.py): sponsors with the most studies, the most completed
FDA-regulated trials with no results posted, the most terminated studies, and the largest trials. Shown unless CLINICALTRIALS_PUBLIC=0
(owner, 2026-12-17 data queue #6)."""

from __future__ import annotations

GROUP_NAME = "trials"
GROUP = {"title": "Clinical trials (ClinicalTrials.gov)", "subtitle": "Trials",
         "definition": "Sponsors with the most registered clinical studies, the most completed FDA-regulated trials with no results posted and the most "
                       "terminated studies, and the largest trials, from ClinicalTrials.gov."}
SOURCE = ("From ClinicalTrials.gov (https://clinicaltrials.gov), the registry of the U.S. National Library of Medicine, public data of the U.S. government. "
          "Studies are registered and updated by their sponsors.")


def _sponsors(value: str, where: str, extra: str = "") -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'ct_sponsor'::text AS subject_kind, c.key AS subject_key, c.name AS subject_name, {norm_sql('c.name')} AS subject_norm,
               '/trials/sponsor/' || c.key AS subject_url, NULL::text AS match, NULL::text AS ein, NULL::text AS org_name, NULL::text AS state,
               'CT'::text AS form_type, extract(year FROM c.last_update)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               ({value})::numeric AS value, NULL::text AS org_url, 'https://clinicaltrials.gov/' AS source_url,
               c.studies, c.phase3, c.with_results, c.results_overdue, c.terminated, c.class {extra}
        FROM ct.sponsors c WHERE ({where})"""
    return _ranked_by_org(inner, "value DESC NULLS LAST, subject_key")


def _largest() -> str:
    from app.boards import _ranked_by_org, norm_sql
    inner = f"""
        SELECT 'ct_study'::text AS subject_kind, s.nct_id AS subject_key, s.title AS subject_name, {norm_sql('s.title')} AS subject_norm,
               '/trials/study/' || s.nct_id AS subject_url, NULL::text AS match, NULL::text AS ein, s.sponsor AS org_name, NULL::text AS state,
               'CT'::text AS form_type, extract(year FROM s.start_date)::int AS tax_year, NULL::bigint AS filing_id, NULL::bigint AS object_id,
               s.enrollment::numeric AS value, NULL::text AS org_url, 'https://clinicaltrials.gov/study/' || s.nct_id AS source_url,
               s.status, s.phase
        FROM ct.studies s WHERE s.study_type = 'INTERVENTIONAL' AND s.enrollment > 0 AND s.enrollment_type = 'ACTUAL'"""
    return _ranked_by_org(inner, "value DESC, subject_key")


def clinicaltrials_boards() -> list:
    from app.boards import Board, Column
    from app.clinicaltrials import PUBLIC
    if not PUBLIC:
        return []
    kw = dict(per_org=True, forms=(), group=GROUP_NAME, kind="trials", year_label="Latest year", org_label="Sponsor",
              source_label="ClinicalTrials.gov", search=True, unit="record")
    return [
        Board("trials-sponsors-most-studies", "The sponsors with the most clinical studies", "Trial Machines",
              "Lead sponsors ranked by the number of studies registered at ClinicalTrials.gov.",
              f"Value = studies for which the organization is the lead sponsor (exact normalized name). {SOURCE}",
              _sponsors("c.studies", "c.studies > 0"), Column("value", "Studies", "num"),
              [Column("phase3", "Phase 3", "num?"), Column("with_results", "With results", "num?"), Column("terminated", "Terminated", "num?"), Column("class", "Class")],
              ["Universities and hospitals appear under each registered name."], **kw),
        Board("trials-sponsors-missing-results", "The sponsors with the most finished trials and no results posted", "Missing Results",
              "Sponsors ranked by completed FDA-regulated interventional studies, finished over a year ago, that have posted no results.",
              f"Value = interventional studies marked FDA-regulated (drug or device) with status Completed, a completion date more than a year ago and no results posted. Some such studies are exempt from the results requirement; ClinicalTrials.gov does not say which. {SOURCE}",
              _sponsors("c.results_overdue", "c.results_overdue > 0"), Column("value", "No results posted", "num"),
              [Column("studies", "All studies", "num?"), Column("with_results", "With results", "num?"), Column("class", "Class")],
              ["This is a count of studies that may be late, not a finding that a law was broken."], **kw),
        Board("trials-sponsors-most-terminated", "The sponsors with the most terminated, withdrawn or suspended studies", "Called Off",
              "Sponsors ranked by studies ended early: terminated, withdrawn or suspended.",
              f"Value = studies with overall status Terminated, Withdrawn or Suspended. {SOURCE}",
              _sponsors("c.terminated", "c.terminated > 0"), Column("value", "Ended early", "num"),
              [Column("studies", "All studies", "num?"), Column("phase3", "Phase 3", "num?"), Column("class", "Class")],
              ["Studies end early for many reasons, including funding and slow enrollment; the reason is on each study page."], **kw),
        Board("trials-largest", "The largest clinical trials", "Biggest Trials",
              "Interventional studies ranked by the number of participants actually enrolled.",
              f"Value = actual enrollment of interventional studies. {SOURCE}",
              _largest(), Column("value", "Participants", "num"),
              [Column("status", "Status"), Column("phase", "Phase")], ["Enrollment is as reported by the sponsor."], **kw),
    ]


ALTERNATIVES = {
    "trials-sponsors-most-studies": ["Trial Machines", "Study Factories", "Most Registered"],
    "trials-sponsors-missing-results": ["Missing Results", "Results Not Posted", "The Quiet Trials"],
    "trials-sponsors-most-terminated": ["Called Off", "Early Endings", "Trials Cut Short"],
    "trials-largest": ["Biggest Trials", "Mega-Trials", "Largest Enrollments"],
}
