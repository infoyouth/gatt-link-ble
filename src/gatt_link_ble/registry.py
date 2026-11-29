"""Registry for self-registering GATT parsers."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from bleak.uuids import normalize_uuid_str

from .const import (
    BATTERY_LEVEL_CHAR_UUID,
    HEART_RATE_MEASUREMENT_CHAR_UUID,
    HUMIDITY_CHAR_UUID,
    PRESSURE_CHAR_UUID,
    TEMPERATURE_CHAR_UUID,
    THINGY_COLOR_CHAR_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
)
from .models import GattDeviceProfile, GattServiceInfo

if TYPE_CHECKING:
    from .parsers.base import BaseGattParser

GATT_PARSER_REGISTRY: dict[str, type[BaseGattParser]] = {}
GATT_DEVICE_PROFILE_REGISTRY: dict[str, GattDeviceProfile] = {}

_CAPABILITIES_BY_CHARACTERISTIC = {
    BATTERY_LEVEL_CHAR_UUID: frozenset({"battery"}),
    HEART_RATE_MEASUREMENT_CHAR_UUID: frozenset({"heart_rate"}),
    TEMPERATURE_CHAR_UUID: frozenset({"temperature"}),
    HUMIDITY_CHAR_UUID: frozenset({"humidity"}),
    PRESSURE_CHAR_UUID: frozenset({"pressure"}),
    THINGY_TEMPERATURE_CHAR_UUID: frozenset({"temperature"}),
    THINGY_PRESSURE_CHAR_UUID: frozenset({"pressure"}),
    THINGY_HUMIDITY_CHAR_UUID: frozenset({"humidity"}),
    THINGY_GAS_CHAR_UUID: frozenset({"eco2", "tvoc"}),
    THINGY_COLOR_CHAR_UUID: frozenset({"illuminance"}),
}


def register_gatt_parser(
    parser_class: type[BaseGattParser],
) -> type[BaseGattParser]:
    """Register a parser class by its normalized service UUID."""
    service_uuid = normalize_uuid_str(parser_class.service_uuid)
    if service_uuid in GATT_PARSER_REGISTRY:
        raise ValueError(f"A parser is already registered for {service_uuid}")

    GATT_PARSER_REGISTRY[service_uuid] = parser_class
    return parser_class


def register_gatt_profile(profile: GattDeviceProfile) -> GattDeviceProfile:
    """Register a device profile by its stable identifier."""
    if profile.profile_id in GATT_DEVICE_PROFILE_REGISTRY:
        raise ValueError(f"A profile is already registered for {profile.profile_id}")

    GATT_DEVICE_PROFILE_REGISTRY[profile.profile_id] = profile
    return profile


def get_profiles_for_services(
    services: Iterable[GattServiceInfo],
    *,
    device_name: str | None = None,
) -> tuple[GattDeviceProfile, ...]:
    """Find profiles whose required service and characteristic signature is present."""
    discovered: dict[str, set[str]] = {}
    for service in services:
        discovered.setdefault(normalize_uuid_str(service.uuid), set()).update(
            normalize_uuid_str(characteristic.uuid)
            for characteristic in service.characteristics
        )
    normalized_name = device_name.casefold() if device_name is not None else None
    matches: list[GattDeviceProfile] = []

    for profile in GATT_DEVICE_PROFILE_REGISTRY.values():
        if profile.device_names and (
            normalized_name is None
            or normalized_name not in {name.casefold() for name in profile.device_names}
        ):
            continue
        if all(
            service.uuid in discovered
            and all(
                not characteristic.required
                or characteristic.uuid in discovered[service.uuid]
                for characteristic in service.characteristics
            )
            for service in profile.services
        ):
            matches.append(profile)

    return tuple(matches)


def get_parsers_for_services(
    service_uuids: Iterable[str],
) -> tuple[BaseGattParser, ...]:
    """Instantiate registered parsers matching the supplied service UUIDs."""
    available_services = {normalize_uuid_str(uuid) for uuid in service_uuids}
    return tuple(
        parser_class()
        for service_uuid, parser_class in GATT_PARSER_REGISTRY.items()
        if service_uuid in available_services
    )


def get_characteristics_for_capabilities(
    parser: BaseGattParser,
    enabled_capabilities: frozenset[str] | None,
) -> tuple[str, ...]:
    """Apply sensor filters while retaining non-sensor parser characteristics."""
    if enabled_capabilities is None:
        return parser.characteristic_uuids
    if not enabled_capabilities:
        return ()

    return tuple(
        char_uuid
        for char_uuid in parser.characteristic_uuids
        if (
            capabilities := _CAPABILITIES_BY_CHARACTERISTIC.get(
                normalize_uuid_str(char_uuid)
            )
        )
        is None
        or capabilities & enabled_capabilities
    )
