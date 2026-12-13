"""Fluval lights of the current CBOR Bluetooth generation, keyed by the product ID in their advertisement.

Product IDs, model names, channel order and spectrum data come from the FluvalConnect app as tabulated in
MrMooreUK/fluvalble (``core/products.py``, ``core/color.py``, Apache-2.0, see NOTICE). Supported models:

- FFF0 / SPP service (5 channels): Reef type (385, 546, 547) and Plant type (386, 545, 548, 563).
- FACEBD service (4 RGBW channels): AquaSky 3.0 LED (532, including model 16641).

Not included on purpose: the old encrypted generation (Plant 3.0, Marine 3.0, AquaSky 2.0, Wing Nano …) and
the Roma & Shaker 2.0 (564, FFF0 with four RGBW channels).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from .protocol import (
    EFFECTS,
    FACEBD_EFFECTS,
    FACEBD_KEY_PRESETS,
    FACEBD_PROTOCOL,
    OLD_EFFECT_NAMES,
    OLD_FACEBD_EFFECT_NAMES,
    SPP_PROTOCOL,
    Levels,
    WireProtocol,
)

type XYZ = tuple[tuple[float, float, float], ...]

# CIE XYZ of each channel at 100 % (FluvalConnect spectra 540_reef.txt / 540_plant.txt / 532_new.txt).
REEF_XYZ: Final[XYZ] = (
    (21.7906687386, 9.9414676113, 38.7075292164),
    (5.4942322607, 3.2727742297, 34.4387197724),
    (8.2095208752, 1.1990824139, 43.3592065119),
    (3.0753180557, 0.2259742721, 14.7089812048),
    (25.9009870538, 26.2050707095, 43.5070407982),
)
PLANT_XYZ: Final[XYZ] = (
    (22.3920710574, 10.2409999495, 40.1904407109),
    (7.5923003076, 3.4514639199, 45.2223151866),
    (24.8292440366, 24.6469740840, 42.8391163250),
    (58.1555996981, 61.9973500549, 68.8180915292),
    (71.8207040683, 65.6183704781, 27.1511230517),
)
AQUASKY_XYZ: Final[XYZ] = (
    (14.5725630448, 6.3977117394, 0.0104668074),
    (4.0578962452, 22.2267611072, 4.5719882134),
    (5.6006505536, 2.4837638299, 33.7614664017),
    (316.6410796045, 311.8652052385, 356.9797398030),
)

REEF_CHANNELS: Final = ("pink", "cyan", "blue", "purple", "cold_white")
PLANT_CHANNELS: Final = ("pink", "blue", "cold_white", "pure_white", "warm_white")
AQUASKY_CHANNELS: Final = ("red", "green", "blue", "white")
# Curated manual RGBW presets (R, G, B, W in %) surfaced only on AquaSky 3.0 RGBW models.
AQUASKY_PRESETS: Final[dict[str, Levels]] = {
    "Balanced Community": (35, 35, 15, 30),
    "Natural Daylight": (40, 30, 20, 50),
    "Crisp White": (20, 20, 20, 100),
    "Planted Growth": (80, 40, 30, 75),
    "Deep Water / Cichlid": (15, 15, 65, 20),
    "Warm Sunset": (85, 35, 10, 15),
    "Evening Twilight": (25, 10, 40, 5),
    "Blue Moonlight": (0, 0, 10, 0),
}
# Every channel name any supported model has (service schemas accept all of them).
ALL_CHANNELS: Final = tuple(dict.fromkeys((*REEF_CHANNELS, *PLANT_CHANNELS, *AQUASKY_CHANNELS)))


@dataclass(frozen=True, slots=True)
class Product:
    product_id: int
    model: str
    family: str  # "reef", "plant", or "aquasky"
    channels: tuple[str, ...]
    xyz: XYZ
    default_on: Levels  # turning on without any known mix: a subtle 20 % blue
    wire: WireProtocol = SPP_PROTOCOL
    effects: Mapping[str, int] = field(default_factory=lambda: EFFECTS)
    old_effect_names: Mapping[str, int] = field(default_factory=lambda: OLD_EFFECT_NAMES)
    rgbw: bool = False  # dedicated white channel for neutral RGB; chromatic requests fit R/G/B only
    presets: Mapping[str, Levels] = field(default_factory=dict)
    onboard_preset_keys: tuple[int, ...] = ()

    @property
    def blue(self) -> int:
        return self.channels.index("blue")

    @property
    def off_levels(self) -> Levels:
        return (0,) * len(self.channels)

    @property
    def effect_names(self) -> dict[int, str]:
        return {code: name for name, code in self.effects.items()}

    @property
    def supports_presets(self) -> bool:
        return bool(self.presets or self.onboard_preset_keys)


def _reef(product_id: int, model: str) -> Product:
    return Product(product_id, model, "reef", REEF_CHANNELS, REEF_XYZ, (0, 0, 20, 0, 0))


def _plant(product_id: int, model: str) -> Product:
    return Product(product_id, model, "plant", PLANT_CHANNELS, PLANT_XYZ, (0, 20, 0, 0, 0))


def _aquasky(product_id: int, model: str) -> Product:
    return Product(
        product_id,
        model,
        "aquasky",
        AQUASKY_CHANNELS,
        AQUASKY_XYZ,
        (0, 0, 20, 0),
        wire=FACEBD_PROTOCOL,
        effects=FACEBD_EFFECTS,
        old_effect_names=OLD_FACEBD_EFFECT_NAMES,
        rgbw=True,
        presets=AQUASKY_PRESETS,
        onboard_preset_keys=FACEBD_KEY_PRESETS,
    )


PRODUCTS: Final[dict[int, Product]] = {
    p.product_id: p
    for p in (
        _reef(385, "A-Sky Aqua 1025mm"),
        _reef(546, "Fluval Reef 4.0 LED"),
        _reef(547, "Fluval Reef Nano 4.0 LED"),
        _plant(386, "Fluval Plant PRO LED"),
        _plant(545, "Fluval Plant 4.0 LED"),
        _plant(548, "Fluval Plant Nano 4.0 LED"),
        _plant(563, "Fluval Siena 2.0"),
        _aquasky(532, "Fluval Aquasky 3.0 LED"),
    )
}
DEFAULT_PRODUCT_ID: Final = 547  # entries of the predecessor without a known product ID were Reef Nano 4.0 lamps
DEFAULT_PRODUCT: Final = PRODUCTS[DEFAULT_PRODUCT_ID]
AQUASKY_PRODUCT_ID: Final = 532
AQUASKY_PRODUCT: Final = PRODUCTS[AQUASKY_PRODUCT_ID]

# Company IDs of the advertisement as Home Assistant reports them (raw bytes FF FF or FF 01, little endian).
COMPANY_IDS: Final = (0xFFFF, 0x01FF, 0xFF01)


def product_id_from_advertisement(manufacturer_data: dict[int, bytes]) -> int | None:
    """Product ID like the app reads it: company FFFF/FF01, big-endian ID at payload offset 8–9."""
    for company, data in manufacturer_data.items():
        if company in COMPANY_IDS and len(data) >= 10:
            return int.from_bytes(data[8:10], "big")
    return None


def has_facebd_service(service_uuids: Iterable[object], service_data: Mapping[Any, Any] | None = None) -> bool:
    """True if an advertisement or config entry exposes a FACEBD service UUID (AquaSky 3.0)."""
    keys = [str(u).lower() for u in service_uuids]
    if service_data:
        keys.extend(str(u).lower() for u in service_data)
    return any(u.startswith("facebd") for u in keys)


def product_for(product_id: object) -> Product | None:
    return PRODUCTS.get(product_id) if isinstance(product_id, int) and not isinstance(product_id, bool) else None
