# How FURP counts companies at an address (UK Companies House)

Written 2026-12-06 after a reporter compared FURP with a live Companies House search for 71-75 Shelton Street.

## Source and freshness
- Free Company Data Product (BasicCompanyDataAsOneFile-YYYY-MM-DD.zip). Companies House posts a new file every day; since 2026-12-02
  the nightly (scripts/nightly.sh, `loader.uk_companies nightly`) downloads and reloads it. The table `uk_companies.meta` row
  `table:company` holds the file name and load time. scripts/health.py (`check_snapshot_age`) flags the load as STUCK after 3 days.
- Dissolved companies are not in the product. The file is a snapshot of the previous day; a live search can be ahead by that day.

## "Active"
- FURP stores the status exactly as Companies House writes it. Two statuses are on the live register as "Active":
  `Active` and `Active - Proposal to Strike off`. The live advanced-search filter "Active" returns both.
- Publish both numbers: plain Active, and Active plus proposal to strike off (the live-search equivalent).

## Same address
- `loader/uk_address.py`: `address_key()` (whole address, spelling and punctuation folded) and `building_key()` (postcode + house
  number or range + street; locality line, care-of text and repeats dropped). Tested in tests/test_uk_address.py.

## Reproduce a count (Dec 6 file, 71-75 Shelton Street, WC2H 9JQ)
Raw file: rows where RegAddress.PostCode starts "WC2H 9" and RegAddress.AddressLine1 + AddressLine2 contain "Shelton Street", by CompanyStatus.
Building key: `building_key(AddressLine1, AddressLine2, PostCode) == 'WC2H9JQ|71-75 SHELTON STREET'`: Active 84,743, Active - Proposal to Strike off 4,299,
total 89,042.
