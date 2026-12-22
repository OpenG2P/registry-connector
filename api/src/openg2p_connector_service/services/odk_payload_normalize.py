"""Normalize ODK Central payloads before partner Jinja templates run.

Live NSR ODK forms send:
- educational_status as title-case labels (Illiterate, Can read and write)
- household locality under location_details.locality_ea_code (not
  household_location_details.household_locality_ea_code)
- household attachments as filenames under household_documents.*

Templates also map these, but reshaping here keeps ingest resilient when
MinIO templates lag behind seed copies.
"""

from __future__ import annotations

import logging
import re
from typing import Any

_logger = logging.getLogger("connector.service.odk_normalize")

_EDUCATION_MAP = {
    "illiterate": "ILLITERATE",
    "can read and write": "CAN_READ_AND_WRITE",
    "can_read_and_write": "CAN_READ_AND_WRITE",
    "never attended": "NEVER_ATTEND",
    "never_attended": "NEVER_ATTEND",
    "never_attend": "NEVER_ATTEND",
    "non formal": "NON_FORMAL",
    "non-formal": "NON_FORMAL",
    "non_formal": "NON_FORMAL",
    "basic": "BASIC",
    "primary": "PRIMARY",
    "intermediary": "INTERMEDIARY",
    "intermediate": "INTERMEDIARY",
    "secondary": "SECONDARY",
    "tertiary": "TERTIARY",
    "higher education": "HIGHER_EDUCATION",
    "higher_education": "HIGHER_EDUCATION",
}


def _education_key(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    text = text.replace("_", " ").replace("-", " ")
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_educational_status(payload: dict[str, Any]) -> None:
    li = payload.get("livelihoods_income")
    if not isinstance(li, dict):
        return
    raw = li.get("educational_status")
    if raw is None or raw == "":
        return
    key = _education_key(raw)
    mapped = _EDUCATION_MAP.get(key) or _EDUCATION_MAP.get(str(raw).strip().lower())
    if mapped:
        li["educational_status"] = mapped


def normalize_household_location(payload: dict[str, Any]) -> None:
    """Copy location_details.* into household_location_details.household_* when missing."""
    location = payload.get("location_details")
    if not isinstance(location, dict):
        return

    hh_loc = payload.get("household_location_details")
    if not isinstance(hh_loc, dict):
        hh_loc = {}
        payload["household_location_details"] = hh_loc

    field_map = {
        "locality_ea_code": "household_locality_ea_code",
        "region_code": "household_region_code",
        "zone_subcity_code": "household_zone_subcity_code",
        "woreda_code": "household_woreda_code",
        "kebele": "household_kebele",
        "address_descriptor": "household_address_descriptor",
        "gps_location": "household_gps_location",
    }
    for src, dest in field_map.items():
        if hh_loc.get(dest) not in (None, "") :
            continue
        value = location.get(src)
        if value not in (None, ""):
            hh_loc[dest] = value


def normalize_odk_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """In-place normalize; returns the same dict for chaining."""
    if not isinstance(payload, dict):
        return payload
    try:
        normalize_educational_status(payload)
        normalize_household_location(payload)
    except Exception:
        _logger.exception("ODK payload normalize failed; continuing with raw mapped data")
    return payload
