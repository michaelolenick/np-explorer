"""Insider and Form D filings load day by day (owner, 2026-12-27), not a quarter at a time."""
import datetime as dt
from pathlib import Path

from loader import sec_daily as S

HEAD = "CONFORMED SUBMISSION TYPE:\t%s\nFILED AS OF DATE:\t\t20261223\n<XML>\n<?xml version=\"1.0\"?>\n"
FORM4 = HEAD % "4" + """<ownershipDocument><periodOfReport>2026-12-21-05:00</periodOfReport>
<issuer><issuerCik>0001201792</issuerCik><issuerName>CUP WORKS INC</issuerName><issuerTradingSymbol>CUPS</issuerTradingSymbol></issuer>
<reportingOwner><reportingOwnerId><rptOwnerCik>0001</rptOwnerCik><rptOwnerName>Doe Pat Q</rptOwnerName></reportingOwnerId>
<reportingOwnerAddress><rptOwnerCity>AUSTIN</rptOwnerCity><rptOwnerState>TX</rptOwnerState></reportingOwnerAddress>
<reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>true</isOfficer><isOther>0</isOther><officerTitle>CEO</officerTitle></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable><nonDerivativeTransaction><securityTitle><value>Common Stock</value></securityTitle><transactionDate><value>2026-12-21</value></transactionDate>
<transactionCoding><transactionCode>S</transactionCode></transactionCoding><transactionAmounts><transactionShares><value>100</value></transactionShares>
<transactionPricePerShare><value>3.4696</value></transactionPricePerShare><transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
<postTransactionAmounts><sharesOwnedFollowingTransaction><value>900</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
<ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature></nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>\n</XML>"""
PERSON = "<relatedPersonInfo><relatedPersonName><firstName>%s</firstName>%s<lastName>%s</lastName></relatedPersonName></relatedPersonInfo>"
FORMD = HEAD % "D" + ("<edgarSubmission><primaryIssuer><cik>0002</cik><entityName>Cup Fund LP</entityName></primaryIssuer><relatedPersonsList>"
    + PERSON % ("Pat", "<middleName>Q</middleName>", "Doe") + PERSON % ("Sam", "", "Roe") + "</relatedPersonsList><offeringData>"
    "<industryGroup><industryGroupType>Pooled Investment Fund</industryGroupType><investmentFundInfo><investmentFundType>Venture Capital Fund</investmentFundType></investmentFundInfo></industryGroup>"
    "<federalExemptionsExclusions><item>06b</item><item>3C</item></federalExemptionsExclusions><typeOfFiling><newOrAmendment><isAmendment>false</isAmendment></newOrAmendment>"
    "<dateOfFirstSale><yetToOccur>true</yetToOccur></dateOfFirstSale></typeOfFiling><offeringSalesAmounts><totalOfferingAmount>Indefinite</totalOfferingAmount>"
    "<totalAmountSold>5</totalAmountSold></offeringSalesAmounts></offeringData></edgarSubmission>\n</XML>")


def test_the_index_keeps_the_wanted_forms_once_each():
    ln = "%-17s%-62s%-12s%-12s%s   "
    idx = "\n".join(ln % (f, "A Company", "123", "20261223", f"edgar/data/{c}/0000000000-26-00000{n}.txt")
                    for f, c, n in (("4", 1, 1), ("4", 2, 1), ("D/A", 3, 2), ("424B4", 4, 3), ("10-K", 5, 4), ("DEF 14A", 6, 5)))
    assert S.index_rows(idx) == [("0000000000-26-000001", "edgar/data/2/0000000000-26-000001.txt"), ("0000000000-26-000002", "edgar/data/3/0000000000-26-000002.txt")]


def test_a_form_4():
    f = S.parse("a", FORM4)
    assert f["sec_insider_filings"] == [("a", "2026q4", dt.date(2026, 12, 23), dt.date(2026, 12, 21), "4", "0001201792", "CUP WORKS INC", "CUPS")]
    assert f["sec_insider_owners"] == [("a", "0001", "Doe Pat Q", "pat q doe", "Director,Officer", "CEO", "AUSTIN", "TX")]
    assert f["sec_insider_trans"] == [("a", 1, "Common Stock", dt.date(2026, 12, 21), "S", 100.0, 3.4696, "D", 900.0, "D")]


def test_a_form_d_and_no_borrowed_middle_name():
    f = S.parse("d", FORMD)
    row = dict(zip(S.COLS["sec_formd"], f["sec_formd"][0]))
    assert row["offering_indefinite"] and row["offering_amount"] is None and row["amount_sold"] == 5 and row["exemptions"] == "06b, 3C"
    assert row["fund_type"] == "Venture Capital Fund" and row["sale_date"] is None and row["is_amendment"] is False
    assert [p[2] for p in f["sec_formd_people"]] == ["Pat Q Doe", "Sam Roe"]
    assert all(len(r) == len(S.COLS[t]) for t, rows in f.items() for r in rows)


def test_it_runs_every_night_and_asks_no_model():
    root = Path(__file__).resolve().parent.parent
    assert [ln for ln in (root / "scripts/nightly.sh").read_text().splitlines() if ln.startswith('src "sec daily" ')]
    assert "haiku_families=0" in (root / "loader/sec_daily.py").read_text()
