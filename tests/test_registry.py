from typing import ClassVar

import pytest

from gatt_link_ble.const import (
    BATTERY_SERVICE_UUID,
    ENVIRONMENTAL_SENSING_SERVICE_UUID,
    HEART_RATE_SERVICE_UUID,
    THINGY_COLOR_CHAR_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
)
from gatt_link_ble.models import (
    GattCharacteristicDefinition,
    GattCharacteristicInfo,
    GattDeviceProfile,
    GattServiceDefinition,
    GattServiceInfo,
)
from gatt_link_ble.parsers import (
    BatteryParser,
    DeviceInfoParser,
    EnvironmentalParser,
    HeartRateParser,
    ThingyEnvironmentParser,
)
from gatt_link_ble.profiles import THINGY52_PROFILE
from gatt_link_ble.registry import (
    GATT_DEVICE_PROFILE_REGISTRY,
    GATT_PARSER_REGISTRY,
    get_characteristics_for_capabilities,
    get_parsers_for_services,
    get_profiles_for_services,
    register_gatt_parser,
    register_gatt_profile,
)

CUSTOM_SERVICE_UUID = "0000ffc0-0000-1000-8000-00805f9b34fb"


def test_built_in_parsers_register_by_service() -> None:
    assert GATT_PARSER_REGISTRY[BATTERY_SERVICE_UUID] is BatteryParser
    assert (
        GATT_PARSER_REGISTRY[ENVIRONMENTAL_SENSING_SERVICE_UUID] is EnvironmentalParser
    )
    assert GATT_PARSER_REGISTRY[HEART_RATE_SERVICE_UUID] is HeartRateParser


def test_external_parser_registers_without_a_device_profile() -> None:
    @register_gatt_parser
    class CustomParser:
        service_uuid: ClassVar[str] = CUSTOM_SERVICE_UUID
        characteristic_uuids: ClassVar[tuple[str, ...]] = ()

        def parse_characteristic(
            self,
            char_uuid: str,
            data: bytearray,
        ) -> dict[str, object]:
            return {}

    try:
        parsers = get_parsers_for_services((CUSTOM_SERVICE_UUID,))

        assert len(parsers) == 1
        assert type(parsers[0]) is CustomParser
        assert CUSTOM_SERVICE_UUID in GATT_PARSER_REGISTRY
        assert CUSTOM_SERVICE_UUID not in {
            profile_service.uuid
            for profile in GATT_DEVICE_PROFILE_REGISTRY.values()
            for profile_service in profile.services
        }
    finally:
        GATT_PARSER_REGISTRY.pop(CUSTOM_SERVICE_UUID, None)


def test_registry_matches_normalized_services_and_ignores_unknown() -> None:
    parsers = get_parsers_for_services(["180d", "180f", "181a", "ffff"])

    assert {type(parser) for parser in parsers} == {
        BatteryParser,
        EnvironmentalParser,
        HeartRateParser,
    }


def test_registry_instantiates_device_information_and_thingy_parsers() -> None:
    parsers = get_parsers_for_services(
        [
            DeviceInfoParser.service_uuid,
            ThingyEnvironmentParser.service_uuid,
        ]
    )

    assert {type(parser) for parser in parsers} == {
        DeviceInfoParser,
        ThingyEnvironmentParser,
    }


def test_characteristic_selection_matches_enabled_capabilities() -> None:
    parser = ThingyEnvironmentParser()

    assert get_characteristics_for_capabilities(
        parser,
        frozenset({"eco2"}),
    ) == (THINGY_GAS_CHAR_UUID,)
    assert get_characteristics_for_capabilities(
        parser,
        frozenset({"humidity", "pressure", "temperature"}),
    ) == (
        THINGY_TEMPERATURE_CHAR_UUID,
        THINGY_PRESSURE_CHAR_UUID,
        THINGY_HUMIDITY_CHAR_UUID,
    )
    assert get_characteristics_for_capabilities(parser, frozenset()) == ()
    assert get_characteristics_for_capabilities(parser, None) == (
        THINGY_TEMPERATURE_CHAR_UUID,
        THINGY_PRESSURE_CHAR_UUID,
        THINGY_HUMIDITY_CHAR_UUID,
        THINGY_GAS_CHAR_UUID,
        THINGY_COLOR_CHAR_UUID,
    )


def test_duplicate_service_registration_is_rejected() -> None:
    with pytest.raises(ValueError, match="already registered"):

        @register_gatt_parser
        class DuplicateBatteryParser:
            service_uuid: ClassVar[str] = BATTERY_SERVICE_UUID
            characteristic_uuids: ClassVar[tuple[str, ...]] = ()

            def parse_characteristic(
                self,
                char_uuid: str,
                data: bytearray,
            ) -> dict[str, object]:
                return {}


def test_thingy52_profile_matches_its_service_signature() -> None:
    service = GattServiceInfo(
        uuid=THINGY52_PROFILE.services[0].uuid,
        handle=1,
        characteristics=tuple(
            GattCharacteristicInfo(
                uuid=characteristic.uuid,
                service_uuid=THINGY52_PROFILE.services[0].uuid,
                handle=handle,
                properties=frozenset({"read"}),
            )
            for handle, characteristic in enumerate(
                THINGY52_PROFILE.services[0].characteristics,
                start=1,
            )
        ),
    )

    assert get_profiles_for_services((service,)) == (THINGY52_PROFILE,)
    assert get_profiles_for_services(()) == ()


def test_invalid_profile_definitions_are_rejected() -> None:
    characteristic = GattCharacteristicDefinition(
        "0000fff1-0000-1000-8000-00805f9b34fb"
    )
    service = GattServiceDefinition(
        "0000fff0-0000-1000-8000-00805f9b34fb",
        (characteristic,),
    )

    with pytest.raises(ValueError, match="Duplicate characteristic"):
        GattServiceDefinition(service.uuid, (characteristic, characteristic))
    with pytest.raises(ValueError, match="profile_id"):
        GattDeviceProfile(profile_id="", name="Test", services=(service,))
    with pytest.raises(ValueError, match="name"):
        GattDeviceProfile(profile_id="test", name=" ", services=(service,))
    with pytest.raises(ValueError, match="at least one service"):
        GattDeviceProfile(profile_id="test", name="Test", services=())
    with pytest.raises(ValueError, match="duplicate services"):
        GattDeviceProfile(
            profile_id="test",
            name="Test",
            services=(service, service),
        )


def test_profile_can_require_an_advertised_device_name() -> None:
    profile = GattDeviceProfile(
        profile_id="test-named-device",
        name="Test Named Device",
        services=(
            GattServiceDefinition(
                "0000fff0-0000-1000-8000-00805f9b34fb",
                (GattCharacteristicDefinition("0000fff1-0000-1000-8000-00805f9b34fb"),),
            ),
        ),
        device_names=("Test BLE Name",),
    )
    service = GattServiceInfo(
        uuid="0000fff0-0000-1000-8000-00805f9b34fb",
        handle=1,
        characteristics=(
            GattCharacteristicInfo(
                uuid="0000fff1-0000-1000-8000-00805f9b34fb",
                service_uuid="0000fff0-0000-1000-8000-00805f9b34fb",
                handle=1,
                properties=frozenset({"read"}),
            ),
        ),
    )

    register_gatt_profile(profile)
    try:
        assert get_profiles_for_services(
            (service,),
            device_name="test ble name",
        ) == (profile,)
        assert get_profiles_for_services((service,), device_name="Other Device") == ()
        assert get_profiles_for_services((service,)) == ()
    finally:
        GATT_DEVICE_PROFILE_REGISTRY.pop(profile.profile_id)


def test_profile_registry_matches_multiple_profiles_and_rejects_duplicates() -> None:
    profile_one = GattDeviceProfile(
        profile_id="test-device-one",
        name="Test Device One",
        services=(
            GattServiceDefinition(
                "0000fff0-0000-1000-8000-00805f9b34fb",
                (
                    GattCharacteristicDefinition(
                        "0000fff1-0000-1000-8000-00805f9b34fb"
                    ),
                    GattCharacteristicDefinition(
                        "0000fff2-0000-1000-8000-00805f9b34fb",
                        required=False,
                    ),
                ),
            ),
        ),
    )
    profile_two = GattDeviceProfile(
        profile_id="test-device-two",
        name="Test Device Two",
        services=(
            GattServiceDefinition(
                "0000ffe0-0000-1000-8000-00805f9b34fb",
                (GattCharacteristicDefinition("0000ffe1-0000-1000-8000-00805f9b34fb"),),
            ),
        ),
    )
    profiles = (profile_one, profile_two)
    services = (
        GattServiceInfo(
            uuid="0000fff0-0000-1000-8000-00805f9b34fb",
            handle=1,
            characteristics=(
                GattCharacteristicInfo(
                    uuid="0000fff1-0000-1000-8000-00805f9b34fb",
                    service_uuid="0000fff0-0000-1000-8000-00805f9b34fb",
                    handle=1,
                    properties=frozenset({"read"}),
                ),
            ),
        ),
        GattServiceInfo(
            uuid="0000ffe0-0000-1000-8000-00805f9b34fb",
            handle=2,
            characteristics=(
                GattCharacteristicInfo(
                    uuid="0000ffe1-0000-1000-8000-00805f9b34fb",
                    service_uuid="0000ffe0-0000-1000-8000-00805f9b34fb",
                    handle=2,
                    properties=frozenset({"notify"}),
                ),
            ),
        ),
    )

    try:
        for profile in profiles:
            assert register_gatt_profile(profile) is profile
        assert get_profiles_for_services(services) == profiles
        with pytest.raises(ValueError, match="already registered"):
            register_gatt_profile(profile_one)
    finally:
        for profile in profiles:
            GATT_DEVICE_PROFILE_REGISTRY.pop(profile.profile_id, None)
