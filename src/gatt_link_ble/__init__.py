"""Asynchronous BLE GATT discovery and parsing."""

from .client import GattLinkClient
from .exceptions import (
    GattConnectionError,
    GattLinkError,
    GattParseError,
    GattTimeoutError,
)
from .models import (
    ConnectionMode,
    DeviceMetadata,
    GattCharacteristicDefinition,
    GattCharacteristicInfo,
    GattCharacteristicValue,
    GattDeviceProfile,
    GattDeviceState,
    GattDiscoverySnapshot,
    GattSensorData,
    GattServiceDefinition,
    GattServiceInfo,
)
from .parsers import BaseGattParser
from .profiles import (
    THINGY52_PROFILE,
    get_profiles_for_services,
    register_gatt_profile,
)
from .registry import register_gatt_parser

__all__ = [
    "BaseGattParser",
    "ConnectionMode",
    "DeviceMetadata",
    "GattCharacteristicDefinition",
    "GattCharacteristicInfo",
    "GattCharacteristicValue",
    "GattConnectionError",
    "GattDeviceProfile",
    "GattDeviceState",
    "GattDiscoverySnapshot",
    "GattLinkClient",
    "GattLinkError",
    "GattParseError",
    "GattSensorData",
    "GattServiceDefinition",
    "GattServiceInfo",
    "GattTimeoutError",
    "THINGY52_PROFILE",
    "get_profiles_for_services",
    "register_gatt_parser",
    "register_gatt_profile",
]
