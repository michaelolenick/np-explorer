import pytest

from loader.uk_address import address_key, building_key, norm_postcode

PC = "WC2H 9JQ"
CANON = address_key("71-75 SHELTON STREET", "COVENT GARDEN", PC)

VARIANTS = [
    ("71-75 Shelton Street", "Covent Garden", PC),
    ("71 - 75 SHELTON STREET", "COVENT GARDEN", PC),
    ("71 -75 Shelton Street", "Covent Garden", PC),
    ("71–75 Shelton Street", "Covent Garden", PC),       # en dash
    ("71—75 Shelton Street", "Covent Garden", PC),       # em dash
    ("71-75, Shelton Street", "Covent Garden", PC),
    ("71-75 Shelton St", "Covent Garden", PC),
    ("71-75 SHELTON STREET,", "COVENT GARDEN.", PC),
    ("  71-75   shelton  street ", " covent garden ", PC),
    ("71-75 Shelton Street", "Covent Garden", "wc2h9jq"),     # no space, lower case
    ("71-75 Shelton Street", "Covent Garden", "WC2H  9JQ"),
    ("71-75 SHELTON STREET, COVENT GARDEN", None, PC),
    ("71-75 SHELTON STREET COVENT GARDEN", "", PC),
    ("71-75 SHELTON STREET SHELTON STREET", "COVENT GARDEN", PC),   # street repeated
    ("71-75 71-75 SHELTON STREET", "COVENT GARDEN", PC),            # number repeated
    ("71-75 SHELTON STREET", "SHELTON STREET COVENT GARDEN", PC),
]


@pytest.mark.parametrize("v", VARIANTS)
def test_variants_fold_to_one_key(v):
    assert address_key(*v) == CANON


def test_town_is_not_part_of_the_key_and_line2_may_be_empty():
    assert address_key("71-75 SHELTON STREET", None, PC) == address_key("71-75 Shelton Street", "", PC)


def test_different_buildings_stay_apart():
    assert address_key("71-75 Shelton Street", None, PC) != address_key("10 Shelton Street", None, PC)
    assert address_key("71-75 Shelton Street", None, PC) != address_key("71-75 Shelton Street", None, "WC2H 9JR")
    assert address_key("6 Richmond Terrace", "Shelton", "ST1 4ND") != address_key("71-75 Shelton Street", None, PC)


def test_missing_and_malformed_postcodes_do_not_crash():
    assert address_key("71-75 Shelton Street", None, None).startswith("|")
    assert address_key("71-75 Shelton Street", None, "").startswith("|")
    assert norm_postcode(" wc2h 9jq ") == "WC2H9JQ"
    assert norm_postcode("not a postcode!") == "NOTAPOSTCODE"


def test_general_not_only_shelton_street():
    assert address_key("Flat 1, 22 High Rd.", None, "N1 1AA") == address_key("FLAT 1 22 HIGH ROAD", None, "n1 1aa")
    assert address_key("5 Park Ave", None, "E1 1AA") == address_key("5 PARK AVENUE", "", "E1 1AA")


BUILDING = building_key("71-75 SHELTON STREET", None, PC)


@pytest.mark.parametrize("v", VARIANTS + [
    ("1ST FORMATIONS LTD, 71-75", "SHELTON STREET", PC),
    ("71-75 SHELTON STREET", "CONVENT GARDEN", PC),
    ("71-75 SHELTON STREET COVENT GARDEN LONDON", "SHELTON STREET", PC),
    ("71-75 SHELTON STREET", "LONDON", PC),
])
def test_building_key_folds_locality_and_care_of(v):
    assert building_key(*v) == BUILDING == "WC2H9JQ|71-75 SHELTON STREET"


def test_building_key_keeps_different_doors_apart():
    assert building_key("10 Shelton Street", None, PC) != BUILDING
    assert building_key("71-75 Shelton Street", None, "WC2H 9JR") != BUILDING
    assert building_key("6 Richmond Terrace", "Shelton", "ST1 4ND") == "ST14ND|6 RICHMOND TERRACE"


def test_building_key_without_street_falls_back_and_never_crashes():
    assert building_key("The Old Mill", None, None) == address_key("The Old Mill", None, None)
    assert building_key(None, None, None) == "|"
