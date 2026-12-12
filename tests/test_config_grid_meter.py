"""Options flow: the optional distributor meter sources on the distribution step."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import voluptuous as vol

from custom_components.oig_cloud.config.grid_meter import (
    grid_meter_source_options,
    is_valid_source,
    validate_grid_meter_sources,
)
from custom_components.oig_cloud.config.steps import WizardMixin
from custom_components.oig_cloud.config_registry import FIELD_REGISTRY

PND = "cez_pnd:859182400000000001_consumption"


class DummyWizard(WizardMixin):
    def __init__(self) -> None:
        super().__init__()
        self.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _eid: None))

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    async def async_step_wizard_summary(self, user_input=None):
        return {"type": "summary", "data": dict(self._wizard_data)}

    def _get_next_step(self, current_step: str) -> str:
        return "wizard_summary"


def _defaults(schema: vol.Schema) -> dict:
    return {
        getattr(key, "schema", key): key.default() if callable(getattr(key, "default", None)) else None
        for key in schema.schema
    }


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("", True),
        (PND, True),
        ("cez_pnd:859182400000000001_production", True),
        ("sensor.elektromer_odber", True),
        ("cez_pnd consumption", False),
        ("cez_pnd:", False),
        ("Sensor.Bad", False),
    ],
)
def test_source_format(value, valid):
    assert is_valid_source(value) is valid


def test_distribution_schema_offers_sources_prefilled_with_current_values():
    flow = DummyWizard()
    flow._wizard_data = {"tariff_count": "single", "grid_meter_import_statistic": PND}
    defaults = _defaults(flow._get_pricing_distribution_schema())
    assert defaults["grid_meter_import_statistic"] == PND
    assert defaults["grid_meter_export_statistic"] == ""


async def test_invalid_source_is_rejected_on_the_distribution_step():
    flow = DummyWizard()
    flow._wizard_data = {"tariff_count": "single"}
    result = await flow.async_step_wizard_pricing_distribution(
        {
            "tariff_count": "single",
            "distribution_fee_vt_kwh": 1.42,
            "vat_rate": 21.0,
            "grid_meter_import_statistic": "spotřeba ČEZ",
        }
    )
    assert result["type"] == "form"
    assert result["errors"] == {"grid_meter_import_statistic": "invalid_statistic_id"}


async def test_valid_source_is_saved_trimmed():
    flow = DummyWizard()
    flow._wizard_data = {"tariff_count": "single"}
    result = await flow.async_step_wizard_pricing_distribution(
        {
            "tariff_count": "single",
            "distribution_fee_vt_kwh": 1.42,
            "vat_rate": 21.0,
            "grid_meter_import_statistic": f"  {PND} ",
            "grid_meter_export_statistic": "",
        }
    )
    assert result["type"] == "summary"
    backend = WizardMixin._map_pricing_to_backend(result["data"])
    assert backend["grid_meter_import_statistic"] == PND
    assert backend["grid_meter_export_statistic"] == ""


def test_unset_sources_map_to_empty_options():
    assert grid_meter_source_options({}) == {
        "grid_meter_import_statistic": "",
        "grid_meter_export_statistic": "",
    }
    assert validate_grid_meter_sources({}) == {}


def test_registry_declares_optional_reloading_fields():
    for key in ("grid_meter_import_statistic", "grid_meter_export_statistic"):
        field = FIELD_REGISTRY[key]
        assert field.section == "pricing"
        assert field.default == ""
        assert field.optional is True
        assert field.reload_on_change is True
