from openg2p_connector_service.services.odk_payload_normalize import (
    normalize_educational_status,
    normalize_household_location,
    normalize_odk_payload,
)


def test_normalize_educational_status_illiterate():
    payload = {"livelihoods_income": {"educational_status": "Illiterate"}}
    normalize_educational_status(payload)
    assert payload["livelihoods_income"]["educational_status"] == "ILLITERATE"


def test_normalize_educational_status_can_read_and_write():
    payload = {"livelihoods_income": {"educational_status": "Can read and write"}}
    normalize_educational_status(payload)
    assert payload["livelihoods_income"]["educational_status"] == "CAN_READ_AND_WRITE"


def test_normalize_household_location_copies_locality():
    payload = {
        "location_details": {
            "locality_ea_code": "Bole",
            "region_code": "addis_ababa",
            "kebele": "01",
        }
    }
    normalize_household_location(payload)
    hh = payload["household_location_details"]
    assert hh["household_locality_ea_code"] == "Bole"
    assert hh["household_region_code"] == "addis_ababa"
    assert hh["household_kebele"] == "01"


def test_normalize_household_location_keeps_existing():
    payload = {
        "location_details": {"locality_ea_code": "FromLocation"},
        "household_location_details": {"household_locality_ea_code": "FromHH"},
    }
    normalize_household_location(payload)
    assert (
        payload["household_location_details"]["household_locality_ea_code"] == "FromHH"
    )


def test_normalize_odk_payload_combined():
    payload = {
        "livelihoods_income": {"educational_status": "Primary"},
        "location_details": {"locality_ea_code": "EA-9"},
    }
    normalize_odk_payload(payload)
    assert payload["livelihoods_income"]["educational_status"] == "PRIMARY"
    assert (
        payload["household_location_details"]["household_locality_ea_code"] == "EA-9"
    )
