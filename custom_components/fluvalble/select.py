"""Modus der Lampe (manuell, Automatik, Profi) und gespeicherte Profile (Profi-Programme)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import FluvalConfigEntry
from .entity import FluvalEntity
from .protocol import EFFECT_NONE, MODES

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: FluvalConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    entities: list[SelectEntity] = [
        FluvalMode(c, "mode", "mode"),
        WeatherEffects(c, "weather_effects", "weather_effects"),
        FluvalProfile(c, "profile", "profile"),
    ]
    if not c.product.wire.framed:
        entities.append(FluvalEffect(c, "effect", "effect"))
    if c.product.supports_presets:
        entities.append(FluvalPreset(c, "preset", "preset"))
    async_add_entities(entities)


class FluvalMode(FluvalEntity, SelectEntity):
    _platform = "select"
    _attr_options = list(MODES)  # noqa: RUF012 (HA-Konvention)

    @property
    def current_option(self) -> str | None:
        return self.coordinator.state.mode

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_mode(option)


class FluvalEffect(FluvalEntity, SelectEntity):
    """One-click native lamp effect selector (4 effects on Reef/Plant, 11 on AquaSky 3.0)."""

    _platform = "select"

    @property
    def options(self) -> list[str]:
        return [EFFECT_NONE, *self.coordinator.product.effects]

    @property
    def current_option(self) -> str:
        return self.coordinator.product.effect_names.get(self.coordinator.state.effect or 0, EFFECT_NONE)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_effect(self.coordinator.product.effects.get(option, 0))


class FluvalPreset(FluvalEntity, SelectEntity):
    """Manual colour presets (built-in RGBW presets, lamp onboard P1–P4, and local custom presets)."""

    _platform = "select"

    @property
    def options(self) -> list[str]:
        return list(self.coordinator.all_presets())

    @property
    def current_option(self) -> str | None:
        return self.coordinator.active_preset()

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_apply_preset(option)


class WeatherEffects(FluvalEntity, SelectEntity):
    """Effekte nach echtem Wetter: aus / nur Gewitter / Gewitter + Wolken."""

    _platform = "select"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = ["off", "storm", "storm_clouds"]  # noqa: RUF012

    @property
    def available(self) -> bool:
        return True

    @property
    def current_option(self) -> str:
        return self.coordinator.weather_fx

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {"weather_entity": self.coordinator.config_entry.options.get("weather_entity")}

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_weather_fx(mode=option)


class FluvalProfile(FluvalEntity, SelectEntity):
    """Saved profiles: picking one writes it as the professional program and switches to mode professional."""

    _platform = "select"

    @property
    def options(self) -> list[str]:
        return [p.name for p in self.coordinator.profiles]

    @property
    def current_option(self) -> str | None:
        """The profile that matches the program in the lamp (None if the lamp holds another program)."""
        return self.coordinator.active_profile()

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_apply_profile(option)
