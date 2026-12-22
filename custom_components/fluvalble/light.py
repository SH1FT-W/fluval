"""Die Lampe als RGB-Licht.

- nur `rgb_color`            → Farbe aus den fünf Kanälen gemischt, Helligkeit bleibt
- `rgb_color` + `brightness` → Farbe, hellster Kanal = `brightness`
- nur `brightness`           → aktuelle (oder zuletzt eingeschaltete) Mischung heller/dunkler
- nichts                     → war sie aus: letzte Mischung (alt: 100 % Weiß, wenn alle Kanäle 0 waren)
- `effect`                   → Effekt der Lampe („off“ = zurück zur Mischung)
- `transition`               → Übergang in kleinen Schritten
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import FluvalConfigEntry
from .color import levels_to_rgb, rgb_to_levels
from .const import DOMAIN, WEEKDAYS
from .entity import FluvalEntity
from .protocol import (
    EFFECT_NONE,
    AutoProgram,
    EffectWindow,
    Levels,
    ProPoint,
    clamp,
)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: FluvalConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([FluvalLight(entry.runtime_data, "light", "light")])


def scaled(levels: Levels, brightness: int) -> Levels:
    """Mischung beibehalten, hellster Kanal = brightness (1–255)."""
    top = max(levels)
    target = brightness / 2.55
    if top == 0:
        return levels
    return tuple(clamp(v * target / top) for v in levels)


def levels_to_rgbw(levels: Levels) -> tuple[int, int, int, int]:
    """Four RGBW percentages → normalized 0–255 RGBW tuple (brightest channel = 255)."""
    top = max(levels)
    if top == 0:
        return (0, 0, 0, 0)
    r, g, b, w = (round(v * 255 / top) for v in levels)
    return (r, g, b, w)


def rgbw_to_levels(rgbw: tuple[int, int, int, int], brightness: int) -> Levels:
    """0–255 RGBW tuple + brightness (1–255) → four 0–100 % channel levels."""
    top = max(rgbw)
    if top == 0:
        return (0, 0, 0, 0)
    scale = max(0, min(255, brightness)) / 255 * 100
    return tuple(clamp(c / top * scale) for c in rgbw)


class FluvalLight(FluvalEntity, LightEntity):
    _platform = "light"
    _attr_supported_features = LightEntityFeature.EFFECT | LightEntityFeature.TRANSITION

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        return {ColorMode.RGBW} if self.coordinator.product.rgbw else {ColorMode.RGB}

    @property
    def effect_list(self) -> list[str]:
        return [EFFECT_NONE, *self.coordinator.product.effects]

    @property
    def is_on(self) -> bool:
        return self.coordinator.lit

    @property
    def color_mode(self) -> ColorMode:
        if self.coordinator.state.effect:
            return ColorMode.ONOFF
        return ColorMode.RGBW if self.coordinator.product.rgbw else ColorMode.RGB

    @property
    def effect(self) -> str:
        return self.coordinator.product.effect_names.get(self.coordinator.state.effect or 0, EFFECT_NONE)

    @property
    def brightness(self) -> int | None:
        if self.coordinator.state.effect:
            return None
        return max(1, round(max(self.coordinator.shown_levels) * 2.55))

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        if not self.coordinator.product.rgbw or self.coordinator.state.effect:
            return None
        levels = self.coordinator.shown_levels
        return levels_to_rgbw(levels if any(levels) else self.coordinator.on_levels())

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        if self.coordinator.product.rgbw or self.coordinator.state.effect:
            return None
        levels = self.coordinator.shown_levels
        p = self.coordinator.product
        return levels_to_rgb(levels if any(levels) else self.coordinator.on_levels(), p.xyz)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Die echten Kanalwerte in % (für Dashboards)."""
        channels = self.coordinator.product.channels
        return {"channels": dict(zip(channels, self.coordinator.shown_levels, strict=True))}

    async def async_turn_on(self, **kwargs: Any) -> None:
        c = self.coordinator
        p = c.product
        if (effect := kwargs.get(ATTR_EFFECT)) is not None:
            code = p.effects.get(effect) or p.old_effect_names.get(effect)
            if code is None and effect != EFFECT_NONE:
                # HA does not check the name against effect_list; an unknown one would silently end the effect.
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_effect",
                    translation_placeholders={"effect": str(effect), "valid": ", ".join(self.effect_list)},
                )
            await c.async_set_effect(code or 0)
            return
        rgb, rgbw, brightness = kwargs.get(ATTR_RGB_COLOR), kwargs.get(ATTR_RGBW_COLOR), kwargs.get(ATTR_BRIGHTNESS)
        if rgb is None and rgbw is None and brightness is None:
            if self.is_on:
                return
            if kwargs.get(ATTR_TRANSITION):
                await c.async_fade(c.on_levels(), kwargs[ATTR_TRANSITION])
            else:
                await c.async_set_power(True)
            return
        # Professional mode: start from what the program shows (like the sliders), not the old manual mix.
        program = c.program_levels()
        base = program if program is not None and any(program) else c.on_levels()
        if rgbw is not None:
            current = max(base) * 2.55 if self.is_on else 255
            levels = rgbw_to_levels(tuple(rgbw), int(brightness if brightness is not None else current))
        elif rgb is not None:
            current = max(base) * 2.55 if self.is_on else 255
            levels = rgb_to_levels(
                tuple(rgb), int(brightness if brightness is not None else current), p.xyz, rgbw=p.rgbw
            )
        else:
            levels = scaled(base, int(brightness or 255))
        await c.async_fade(levels, kwargs.get(ATTR_TRANSITION))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Wirklich aus (Licht-aus-Befehl). Die Kanalwerte bleiben für das nächste Einschalten."""
        c = self.coordinator
        if kwargs.get(ATTR_TRANSITION) and self.is_on:
            await c.async_fade(c.product.off_levels, kwargs[ATTR_TRANSITION])
            return
        await c.async_set_power(False)

    async def async_set_channels(self, transition: float | None = None, **channels: int) -> None:
        """Dienst fluvalble.set_channels: Kanäle in %, nicht genannte bleiben wie sie sind."""
        c = self.coordinator
        if not channels:
            # Writing the current values would end the lamp's program or a running effect.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_channels")
        names = c.product.channels
        if unknown := sorted(set(channels) - set(names)):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_channel",
                translation_placeholders={"channels": ", ".join(unknown), "valid": ", ".join(names)},
            )
        levels = tuple(channels.get(name, value) for name, value in zip(names, c.shown_levels, strict=True))
        await c.async_fade(levels, transition)

    async def async_set_timed_effects(self, windows: list[dict[str, Any]]) -> None:
        """Dienst fluvalble.set_timed_effects: bis zu 7 Zeitfenster in die Lampe schreiben (leer = alle löschen)."""
        effects = self.coordinator.product.effects
        parsed: list[EffectWindow] = []
        for w in windows:
            effect_code = effects.get(w["effect"])
            if effect_code is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_effect",
                    translation_placeholders={"effect": str(w["effect"]), "valid": ", ".join(effects)},
                )
            parsed.append(
                EffectWindow(
                    w["start"],
                    w["end"],
                    effect_code,
                    tuple(sorted(WEEKDAYS[d] for d in w.get("weekdays") or WEEKDAYS)),
                    w.get("enabled", True),
                )
            )
        await self.coordinator.async_set_timed_effects(parsed)

    async def async_set_pro_program(self, points: list[dict[str, Any]], activate: bool = True) -> None:
        """Dienst fluvalble.set_pro_program: Tagesablauf als Profi-Programm in die Lampe."""
        await self.coordinator.async_set_pro_program(
            [ProPoint(p["time"], tuple(p.get(c, 0) for c in self.coordinator.product.channels)) for p in points],
            activate,
        )

    async def async_set_auto_program(
        self,
        sunrise: int,
        sunrise_ramp_min: int,
        sunset: int,
        sunset_ramp_min: int,
        day: dict[str, int],
        night: dict[str, int],
        sleep: int | None = None,
        activate: bool = True,
    ) -> None:
        """Dienst fluvalble.set_auto_program: Automatik-Programm (Sonnenauf-/untergang, Schlafenszeit) setzen."""
        names = self.coordinator.product.channels
        for bank in (day, night):
            if unknown := sorted(set(bank) - set(names)):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_channel",
                    translation_placeholders={"channels": ", ".join(unknown), "valid": ", ".join(names)},
                )
        auto = AutoProgram(
            sunrise=sunrise,
            sunrise_ramp=sunrise_ramp_min,
            sunset=sunset,
            sunset_ramp=sunset_ramp_min,
            sleep=sleep,
            day=tuple(day.get(c, 0) for c in names),
            night=tuple(night.get(c, 0) for c in names),
        )
        await self.coordinator.async_set_auto_program(auto, activate)

    async def async_get_programs(self) -> dict[str, Any]:
        """Dienst fluvalble.get_programs: Automatik-, Profi-Programm und zeitgesteuerte Effekte der Lampe."""
        return self.coordinator.programs()

    async def async_save_profile(self, name: str | None = None) -> None:
        """Dienst fluvalble.save_profile: aktuelles Profi-Programm der Lampe unter einem Namen speichern."""
        await self.coordinator.async_save_profile(name=name)

    async def async_save_preset(self, name: str) -> None:
        """Dienst fluvalble.save_preset: aktuelle Kanalmischung als lokales Farb-Preset speichern."""
        await self.coordinator.async_save_color_preset(name)
