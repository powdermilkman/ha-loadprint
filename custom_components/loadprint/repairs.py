"""Repairs: name (or ignore) the appliances Loadprint has found."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import data_entry_flow
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector

from .const import DOMAIN
from .hub import LoadprintHub, candidate_placeholders

ACTION_NAME = "name"
ACTION_IGNORE = "ignore"


class CandidateFixFlow(RepairsFlow):
    def __init__(self, entry_id: str, candidate_id: str) -> None:
        self._entry_id = entry_id
        self._candidate_id = candidate_id

    def _hub(self) -> LoadprintHub | None:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        return getattr(entry, "runtime_data", None) if entry else None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> data_entry_flow.FlowResult:
        hub = self._hub()
        cand = hub.find_candidate(self._candidate_id) if hub else None
        if hub is None or cand is None:
            return self.async_abort(reason="candidate_gone")
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("action") == ACTION_IGNORE:
                await hub.async_ignore_candidate(cand)
                return self.async_create_entry(data={})
            name = (user_input.get("name") or "").strip()
            if name:
                await hub.async_name_candidate(cand, name)
                return self.async_create_entry(data={})
            errors["name"] = "name_required"
        suggested = cand.get("suggested_name")
        schema = vol.Schema(
            {
                vol.Required("action", default=ACTION_NAME): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[ACTION_NAME, ACTION_IGNORE], translation_key="candidate_action"
                    )
                ),
                vol.Optional("name", **({"description": {"suggested_value": suggested}} if suggested else {})): str,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders=candidate_placeholders(cand),
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    if issue_id.startswith("candidate_") and data:
        return CandidateFixFlow(str(data["entry_id"]), str(data["candidate_id"]))
    return ConfirmRepairFlow()
