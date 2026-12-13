"""Saved manual colour presets, kept in the config entry options.

Stored as ``{"name": str, "levels": [c1, ...]}`` under the option ``color_presets``.
Unreadable entries are preserved verbatim on save so future formats are never lost.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .const import CONF_COLOR_PRESETS, PROFILE_NAME_MAX
from .protocol import Levels, clamp


@dataclass(frozen=True, slots=True)
class ColorPreset:
    name: str
    levels: Levels

    def as_option(self) -> dict[str, Any]:
        return {"name": self.name, "levels": list(self.levels)}


def _preset(raw: Any, channel_count: int) -> ColorPreset | None:
    if not isinstance(raw, Mapping):
        return None
    name, levels = raw.get("name"), raw.get("levels")
    if not isinstance(name, str) or not 0 < len(name.strip()) <= PROFILE_NAME_MAX:
        return None
    if not isinstance(levels, list | tuple) or len(levels) != channel_count:
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100 for v in levels):
        return None
    return ColorPreset(name.strip(), tuple(clamp(v) for v in levels))


def load(options: Mapping[str, Any], channel_count: int) -> list[ColorPreset]:
    """Valid colour presets from options; broken or duplicate entries are skipped."""
    result: list[ColorPreset] = []
    raw = options.get(CONF_COLOR_PRESETS)
    for item in raw if isinstance(raw, list) else []:
        if (preset := _preset(item, channel_count)) is not None and all(p.name != preset.name for p in result):
            result.append(preset)
    return result


def unreadable(options: Mapping[str, Any], channel_count: int) -> list[Any]:
    """Raw entries skipped by ``load``, preserved intact when saving."""
    raw = options.get(CONF_COLOR_PRESETS)
    kept: set[str] = set()
    result = []
    for item in raw if isinstance(raw, list) else []:
        preset = _preset(item, channel_count)
        if preset is None or preset.name in kept:
            result.append(item)
        else:
            kept.add(preset.name)
    return result


def dump(presets: Iterable[ColorPreset], options: Mapping[str, Any], channel_count: int) -> list[Any]:
    """Serialized option value: given presets plus any unreadable raw entries."""
    return [*(p.as_option() for p in presets), *unreadable(options, channel_count)]


def describe(preset: ColorPreset) -> str:
    """Short channel summary for the options dialog, e.g. ``35/35/15/30``."""
    return "/".join(map(str, preset.levels))
