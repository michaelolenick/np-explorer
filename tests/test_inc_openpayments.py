"""Nightly Open Payments check: the publication of each detail file is read from CMS's catalog."""
import datetime as dt

from loader import openpayments as op


def test_catalog_files():
    items = [{"title": "2025 General Payment Data", "distribution": [{"downloadURL": "https://download.cms.gov/x/OP_DTL_GNRL_PGYR2025_P06302026_06032026.csv"}]},
             {"title": "2025 payments grouped by covered recipient", "distribution": [{"downloadURL": "https://download.cms.gov/x/S_P06302026_06032026.csv"}]}]
    got = op.catalog_files(items)
    assert list(got) == [("g", 2025)] and got[("g", 2025)][0] == "P06302026_06032026"
    assert op.pub_date("P06302026_06032026") == dt.date(2026, 6, 30) < op.pub_date("P01232027_01102027")
