"""Nordic Thingy:52 device profile."""

from ..const import (
    THINGY_COLOR_CHAR_UUID,
    THINGY_ENVIRONMENT_SERVICE_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
)
from ..models import (
    GattCharacteristicDefinition,
    GattDeviceProfile,
    GattServiceDefinition,
)
from ..registry import register_gatt_profile

THINGY52_PROFILE = register_gatt_profile(
    GattDeviceProfile(
        profile_id="nordic-thingy-52",
        name="Nordic Thingy:52",
        services=(
            GattServiceDefinition(
                uuid=THINGY_ENVIRONMENT_SERVICE_UUID,
                characteristics=(
                    GattCharacteristicDefinition(THINGY_TEMPERATURE_CHAR_UUID),
                    GattCharacteristicDefinition(THINGY_PRESSURE_CHAR_UUID),
                    GattCharacteristicDefinition(THINGY_HUMIDITY_CHAR_UUID),
                    GattCharacteristicDefinition(THINGY_GAS_CHAR_UUID),
                    GattCharacteristicDefinition(THINGY_COLOR_CHAR_UUID),
                ),
            ),
        ),
    )
)
