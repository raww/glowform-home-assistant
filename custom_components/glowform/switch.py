"""Glowform show switch: on while a room effect is playing."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import GlowformConfigEntry
from .entity import GlowformEntity


async def async_setup_entry(hass: HomeAssistant, entry: GlowformConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([GlowformShowSwitch(entry.runtime_data, entry.entry_id, "show")])


class GlowformShowSwitch(GlowformEntity, SwitchEntity):
    _attr_translation_key = "show"
    _attr_icon = "mdi:string-lights"

    @property
    def is_on(self) -> bool:
        return self.hub.player.playing

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s = self.hub.status()
        return {
            "show": s["title"],
            "room": s["room"],
            "lights": [l["name"] for l in s["lights"]],
            "problems": [l["problem"] for l in s["lights"] if l.get("problem") and l.get("ok") is False],
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self.hub.play()
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.hub.stop()
