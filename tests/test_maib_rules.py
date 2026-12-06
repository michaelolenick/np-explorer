from loader import maib_rules as r

A = """
    1.1   Particulars of Audacious and accident
          SHIP PARTICULARS
          Vessel’s name                      Audacious
          Flag                               British
          Classification society             Not applicable
          Fishing numbers                    BF 83
          Type                               Twin rig stern trawler
          Registered owner                   Deveron Fishing Company, Buckie
          Manager(s)                         Deveron Fishing Company, Buckie
          Construction                       Steel, built Navia, Spain, 1999
"""
B = """
    1.1     PARTICULARS OF GULSER ANA AND ACCIDENT

    Vessel details

    Registered owner         :   TNR Denizcilik

    Manager(s)               :   Mardeniz Denizcilik

    Port of registry         :   Istanbul

    Flag                     :   Turkey

    Type                     :   Bulk carrier
"""
C = """
      Vessel details
      Registered owner &        :   Rederi AB Donsötank, Donsö, Sweden
      Technical Managers

      Port of registry & flag   :   Donsö, Sweden
"""


def test_fishing_vessel_table():
    p = r.parse("x", A)
    assert p["vessels"][0]["name"] == "Audacious" and p["vessels"][0]["flag"] == "British"
    assert {"name": "Deveron Fishing Company", "role": "owner"} in p["companies"]
    assert {"name": "Deveron Fishing Company", "role": "manager"} in p["companies"]


def test_colon_table_and_title_vessel_name():
    p = r.parse("x", B)
    assert p["vessels"][0]["name"] == "GULSER ANA"
    assert {c["name"] for c in p["companies"]} == {"TNR Denizcilik", "Mardeniz Denizcilik"}
    assert any(c["role"] == "manager" for c in p["companies"])


def test_owner_and_managers_label_and_location_dropped():
    p = r.parse("x", C)
    assert p["companies"] and p["companies"][0]["name"] == "Rederi AB Donsötank" and p["companies"][0]["role"] == "owner and manager"


def test_people_and_placeholders_are_not_companies():
    assert r._company("Mr J Smith") is None
    assert r._company("Not applicable") is None
    assert r._company("J Smith") is None
    assert r._company("Smith Fishing Ltd, Peterhead") == "Smith Fishing Ltd"


def test_no_table_no_entities():
    assert r.parse("t", "Nothing relevant here.") == {"vessels": [], "companies": []}
