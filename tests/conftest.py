from collections.abc import Callable
from typing import Protocol
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from bleak.assigned_numbers import CharacteristicPropertyName
from bleak.backends.characteristic import (
    BleakGATTCharacteristic,
)
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTService, BleakGATTServiceCollection
from bleak.uuids import normalize_uuid_str
from bleak_retry_connector import BleakClientWithServiceCache

from gatt_link_ble.const import (
    BATTERY_LEVEL_CHAR_UUID,
    BATTERY_SERVICE_UUID,
    DEVICE_INFORMATION_SERVICE_UUID,
    ENVIRONMENTAL_SENSING_SERVICE_UUID,
    FIRMWARE_REVISION_CHAR_UUID,
    HARDWARE_REVISION_CHAR_UUID,
    HEART_RATE_MEASUREMENT_CHAR_UUID,
    HEART_RATE_SERVICE_UUID,
    HUMIDITY_CHAR_UUID,
    MANUFACTURER_NAME_CHAR_UUID,
    MODEL_NUMBER_CHAR_UUID,
    PRESSURE_CHAR_UUID,
    TEMPERATURE_CHAR_UUID,
    THINGY_COLOR_CHAR_UUID,
    THINGY_ENVIRONMENT_SERVICE_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
)


class ServiceCollectionFactory(Protocol):
    def __call__(
        self,
        characteristics: dict[str, list[CharacteristicPropertyName]],
        *,
        service_uuids: dict[str, str] | None = None,
    ) -> MagicMock: ...


type ClientFactory = Callable[[MagicMock], MagicMock]

_SERVICE_BY_CHARACTERISTIC = {
    BATTERY_LEVEL_CHAR_UUID: BATTERY_SERVICE_UUID,
    FIRMWARE_REVISION_CHAR_UUID: DEVICE_INFORMATION_SERVICE_UUID,
    HARDWARE_REVISION_CHAR_UUID: DEVICE_INFORMATION_SERVICE_UUID,
    HEART_RATE_MEASUREMENT_CHAR_UUID: HEART_RATE_SERVICE_UUID,
    MANUFACTURER_NAME_CHAR_UUID: DEVICE_INFORMATION_SERVICE_UUID,
    MODEL_NUMBER_CHAR_UUID: DEVICE_INFORMATION_SERVICE_UUID,
    HUMIDITY_CHAR_UUID: ENVIRONMENTAL_SENSING_SERVICE_UUID,
    PRESSURE_CHAR_UUID: ENVIRONMENTAL_SENSING_SERVICE_UUID,
    TEMPERATURE_CHAR_UUID: ENVIRONMENTAL_SENSING_SERVICE_UUID,
    THINGY_GAS_CHAR_UUID: THINGY_ENVIRONMENT_SERVICE_UUID,
    THINGY_COLOR_CHAR_UUID: THINGY_ENVIRONMENT_SERVICE_UUID,
    THINGY_HUMIDITY_CHAR_UUID: THINGY_ENVIRONMENT_SERVICE_UUID,
    THINGY_PRESSURE_CHAR_UUID: THINGY_ENVIRONMENT_SERVICE_UUID,
    THINGY_TEMPERATURE_CHAR_UUID: THINGY_ENVIRONMENT_SERVICE_UUID,
}


@pytest.fixture
def ble_device() -> BLEDevice:
    return BLEDevice("AA:BB:CC:DD:EE:FF", "Test Device", {})


@pytest.fixture
def service_collection_factory() -> ServiceCollectionFactory:
    def build(
        characteristics: dict[str, list[CharacteristicPropertyName]],
        *,
        service_uuids: dict[str, str] | None = None,
    ) -> MagicMock:
        collection = MagicMock(spec=BleakGATTServiceCollection)
        services: dict[int, BleakGATTService] = {}
        services_by_uuid: dict[str, BleakGATTService] = {}
        characteristics_by_uuid: dict[str, BleakGATTCharacteristic] = {}
        service_by_characteristic = {
            uuid: (service_uuids or {}).get(
                uuid,
                _SERVICE_BY_CHARACTERISTIC.get(uuid),
            )
            for uuid in characteristics
        }
        missing_service_uuids = [
            uuid
            for uuid, service_uuid in service_by_characteristic.items()
            if service_uuid is None
        ]
        if missing_service_uuids:
            raise ValueError(
                f"Missing service UUIDs for characteristics: {missing_service_uuids}"
            )
        complete_service_map = {
            uuid: service_uuid
            for uuid, service_uuid in service_by_characteristic.items()
            if service_uuid is not None
        }
        for handle, service_uuid in enumerate(
            sorted(set(complete_service_map.values())),
            start=1,
        ):
            service = BleakGATTService(None, handle, service_uuid)
            services[handle] = service
            services_by_uuid[service_uuid] = service

        for handle, (char_uuid, properties) in enumerate(
            characteristics.items(),
            start=1,
        ):
            service = services_by_uuid[complete_service_map[char_uuid]]
            characteristic = BleakGATTCharacteristic(
                None,
                handle,
                char_uuid,
                properties,
                lambda: 20,
                service,
            )
            service.add_characteristic(characteristic)
            characteristics_by_uuid[char_uuid] = characteristic

        collection.services = services

        def get_characteristic(specifier: object) -> BleakGATTCharacteristic | None:
            if isinstance(specifier, int):
                return next(
                    (
                        characteristic
                        for characteristic in characteristics_by_uuid.values()
                        if characteristic.handle == specifier
                    ),
                    None,
                )
            return characteristics_by_uuid.get(normalize_uuid_str(str(specifier)))

        collection.get_characteristic = Mock(side_effect=get_characteristic)
        return collection

    return build


@pytest.fixture
def client_factory() -> ClientFactory:
    def build(services: MagicMock) -> MagicMock:
        client = MagicMock(spec=BleakClientWithServiceCache)
        client.services = services
        client.read_gatt_char = AsyncMock(return_value=bytearray())
        client.write_gatt_char = AsyncMock()
        client.start_notify = AsyncMock()
        client.stop_notify = AsyncMock()
        client.disconnect = AsyncMock()
        return client

    return build
