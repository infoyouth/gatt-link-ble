"""Built-in BLE device profiles and profile registration helpers."""

from ..registry import (
    GATT_DEVICE_PROFILE_REGISTRY,
    get_profiles_for_services,
    register_gatt_profile,
)
from .thingy52 import THINGY52_PROFILE

__all__ = [
    "GATT_DEVICE_PROFILE_REGISTRY",
    "THINGY52_PROFILE",
    "get_profiles_for_services",
    "register_gatt_profile",
]
