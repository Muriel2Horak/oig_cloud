"""Options-flow fields for the distributor's meter readings (grid_metering)."""

from __future__ import annotations

from typing import Any, Dict, Mapping

import voluptuous as vol
from homeassistant.core import valid_entity_id

from ..const import CONF_GRID_METER_EXPORT_STATISTIC, CONF_GRID_METER_IMPORT_STATISTIC

GRID_METER_KEYS = (CONF_GRID_METER_IMPORT_STATISTIC, CONF_GRID_METER_EXPORT_STATISTIC)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def is_valid_source(value: str) -> bool:
    """Empty, an external statistic (``domain:name``) or an entity ID."""
    if not value:
        return True
    if valid_entity_id(value):
        return True
    from homeassistant.components.recorder.statistics import valid_statistic_id

    return valid_statistic_id(value)


def grid_meter_source_fields(defaults: Mapping[str, Any]) -> Dict[Any, Any]:
    """Optional text fields, prefilled with the current values."""
    return {
        vol.Optional(key, default=_clean(defaults.get(key))): str
        for key in GRID_METER_KEYS
    }


def validate_grid_meter_sources(user_input: Mapping[str, Any]) -> Dict[str, str]:
    return {
        key: "invalid_statistic_id"
        for key in GRID_METER_KEYS
        if not is_valid_source(_clean(user_input.get(key)))
    }


def grid_meter_source_options(wizard_data: Mapping[str, Any]) -> Dict[str, str]:
    """Stored option values: trimmed, empty when not configured."""
    return {key: _clean(wizard_data.get(key)) for key in GRID_METER_KEYS}
