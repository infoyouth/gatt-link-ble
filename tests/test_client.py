import asyncio
import struct
from collections.abc import Callable
from datetime import UTC
from typing import ClassVar, Protocol
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from bleak.assigned_numbers import CharacteristicPropertyName
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache

from gatt_link_ble import ConnectionMode, GattLinkClient
from gatt_link_ble.const import (
    BATTERY_LEVEL_CHAR_UUID,
    BATTERY_SERVICE_UUID,
    ENVIRONMENTAL_SENSING_SERVICE_UUID,
    FIRMWARE_REVISION_CHAR_UUID,
    HEART_RATE_MEASUREMENT_CHAR_UUID,
    HUMIDITY_CHAR_UUID,
    MANUFACTURER_NAME_CHAR_UUID,
    MODEL_NUMBER_CHAR_UUID,
    PRESSURE_CHAR_UUID,
    TEMPERATURE_CHAR_UUID,
    THINGY_COLOR_CHAR_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
)
from gatt_link_ble.exceptions import (
    GattConnectionError,
    GattParseError,
    GattTimeoutError,
)
from gatt_link_ble.models import (
    GattCharacteristicDefinition,
    GattDeviceProfile,
    GattSensorData,
    GattServiceDefinition,
)
from gatt_link_ble.registry import (
    GATT_DEVICE_PROFILE_REGISTRY,
    GATT_PARSER_REGISTRY,
    register_gatt_profile,
)


class ServiceCollectionFactory(Protocol):
    def __call__(
        self,
        characteristics: dict[str, list[CharacteristicPropertyName]],
        *,
        service_uuids: dict[str, str] | None = None,
    ) -> MagicMock: ...


type ClientFactory = Callable[[MagicMock], MagicMock]

UNKNOWN_SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
UNKNOWN_READ_WRITE_CHAR_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
UNKNOWN_NOTIFY_CHAR_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"
CUSTOM_PARSER_SERVICE_UUID = "0000ffd0-0000-1000-8000-00805f9b34fb"
CUSTOM_PARSER_CHARACTERISTIC_UUID = "0000ffd1-0000-1000-8000-00805f9b34fb"


@pytest.mark.asyncio
async def test_poll_reads_metadata_and_sensors_then_disconnects(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {
            BATTERY_LEVEL_CHAR_UUID: ["read"],
            MANUFACTURER_NAME_CHAR_UUID: ["read"],
            MODEL_NUMBER_CHAR_UUID: ["read"],
            FIRMWARE_REVISION_CHAR_UUID: ["read"],
            TEMPERATURE_CHAR_UUID: ["read"],
            PRESSURE_CHAR_UUID: ["read"],
        }
    )
    client = client_factory(services)
    payloads = {
        BATTERY_LEVEL_CHAR_UUID: bytearray(b"\x64"),
        MANUFACTURER_NAME_CHAR_UUID: bytearray(b"Nordic"),
        MODEL_NUMBER_CHAR_UUID: bytearray(b"Thingy"),
        FIRMWARE_REVISION_CHAR_UUID: bytearray(b"1.2"),
        TEMPERATURE_CHAR_UUID: bytearray(struct.pack("<h", -1245)),
        PRESSURE_CHAR_UUID: bytearray(struct.pack("<I", 1_013_250)),
    }

    async def read_characteristic(
        characteristic: BleakGATTCharacteristic,
    ) -> bytearray:
        return payloads[characteristic.uuid]

    client.read_gatt_char.side_effect = read_characteristic
    establish = AsyncMock(side_effect=[client, client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    provider = Mock(return_value=ble_device)
    gatt_client = GattLinkClient(
        provider,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    state = await gatt_client.poll()
    await gatt_client.poll()

    assert state.address == "AA:BB:CC:DD:EE:FF"
    assert state.metadata.manufacturer == "Nordic"
    assert state.metadata.model == "Thingy"
    assert state.metadata.firmware_revision == "1.2"
    assert state.sensors.battery == 100
    assert state.sensors.temperature == -12.45
    assert state.sensors.pressure == 1013.25
    assert BATTERY_LEVEL_CHAR_UUID in state.supported_features
    connection_args = establish.await_args
    assert connection_args is not None
    assert connection_args.kwargs["max_attempts"] == 3
    assert connection_args.args[1] is ble_device
    assert connection_args.kwargs["timeout"] == 10.0
    assert (
        sum(
            call.args[0].uuid == MANUFACTURER_NAME_CHAR_UUID
            for call in client.read_gatt_char.await_args_list
        )
        == 1
    )
    assert client.disconnect.await_count == 2


@pytest.mark.asyncio
async def test_poll_updates_heart_rate_sensor(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({HEART_RATE_MEASUREMENT_CHAR_UUID: ["read"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(struct.pack("<BB", 0, 72))
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device, ConnectionMode.POLL_AND_DISCONNECT)

    state = await gatt_client.poll()

    assert state.sensors.heart_rate == 72
    assert HEART_RATE_MEASUREMENT_CHAR_UUID in state.supported_features


@pytest.mark.asyncio
async def test_poll_continues_after_a_characteristic_read_fails(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory(
        {
            BATTERY_LEVEL_CHAR_UUID: ["read"],
            TEMPERATURE_CHAR_UUID: ["read"],
        }
    )
    client = client_factory(services)

    async def read_characteristic(
        characteristic: BleakGATTCharacteristic,
    ) -> bytearray:
        if characteristic.uuid == BATTERY_LEVEL_CHAR_UUID:
            raise BleakError("battery read failed")
        return bytearray(struct.pack("<h", 2050))

    client.read_gatt_char.side_effect = read_characteristic
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    state = await gatt_client.poll()

    assert state.sensors.temperature == 20.5
    assert state.sensors.battery is None
    assert "battery read failed" in caplog.text
    assert state.last_updated.tzinfo is UTC
    diagnostics = gatt_client.get_diagnostics()
    assert diagnostics["failed_characteristics"] == [BATTERY_LEVEL_CHAR_UUID]
    assert diagnostics["last_error"] == "battery read failed"
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_device_metadata_parser_output_raises_gatt_parse_error(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gatt_link_ble.parsers.device_info import DeviceInfoParser

    services = service_collection_factory(
        {MANUFACTURER_NAME_CHAR_UUID: ["read"]},
    )
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"Nordic")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )

    def invalid_metadata(
        _self: DeviceInfoParser,
        _characteristic_uuid: str,
        _data: bytearray,
    ) -> dict[str, object]:
        return {"manufacturer": 123}

    monkeypatch.setattr(DeviceInfoParser, "parse_characteristic", invalid_metadata)
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    with pytest.raises(GattParseError, match="non-string manufacturer"):
        await gatt_client.poll()


@pytest.mark.asyncio
async def test_poll_continues_after_device_metadata_read_fails(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory(
        {
            BATTERY_LEVEL_CHAR_UUID: ["read"],
            MANUFACTURER_NAME_CHAR_UUID: ["read"],
            MODEL_NUMBER_CHAR_UUID: ["read"],
        }
    )
    client = client_factory(services)

    async def read_characteristic(
        characteristic: BleakGATTCharacteristic,
    ) -> bytearray:
        if characteristic.uuid == MANUFACTURER_NAME_CHAR_UUID:
            raise BleakError("manufacturer read failed")
        if characteristic.uuid == MODEL_NUMBER_CHAR_UUID:
            return bytearray(b"Thingy")
        return bytearray(b"\x40")

    client.read_gatt_char.side_effect = read_characteristic
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    state = await gatt_client.poll()

    assert state.metadata.manufacturer is None
    assert state.metadata.model == "Thingy"
    assert state.sensors.battery == 64
    assert "manufacturer read failed" in caplog.text


@pytest.mark.asyncio
async def test_poll_raises_connection_error_when_all_characteristic_reads_fail(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read"]})
    client = client_factory(services)
    client.read_gatt_char.side_effect = BleakError("device unavailable")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    with pytest.raises(GattConnectionError, match="any available"):
        await gatt_client.poll()

    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_enabled_capabilities_filter_push_reads_and_subscriptions(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {
            BATTERY_LEVEL_CHAR_UUID: ["read", "notify"],
            HUMIDITY_CHAR_UUID: ["read", "notify"],
            TEMPERATURE_CHAR_UUID: ["read", "notify"],
        }
    )
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(struct.pack("<h", 2050))
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        enabled_capabilities={"temperature"},
    )

    await gatt_client.start()

    read_uuids = {call.args[0].uuid for call in client.read_gatt_char.await_args_list}
    notify_uuids = {call.args[0].uuid for call in client.start_notify.await_args_list}
    assert read_uuids == {TEMPERATURE_CHAR_UUID}
    assert notify_uuids == {TEMPERATURE_CHAR_UUID}
    assert gatt_client.state.supported_features == frozenset(
        {BATTERY_LEVEL_CHAR_UUID, HUMIDITY_CHAR_UUID, TEMPERATURE_CHAR_UUID}
    )
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_empty_capability_set_disables_sensor_io(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device, enabled_capabilities=set())

    await gatt_client.start()

    client.read_gatt_char.assert_not_awaited()
    client.start_notify.assert_not_awaited()
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_push_continues_after_one_notification_subscription_fails(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory(
        {
            BATTERY_LEVEL_CHAR_UUID: ["notify"],
            TEMPERATURE_CHAR_UUID: ["notify"],
        }
    )
    client = client_factory(services)

    async def start_notify(
        characteristic: BleakGATTCharacteristic,
        _callback: object,
    ) -> None:
        if characteristic.uuid == BATTERY_LEVEL_CHAR_UUID:
            raise BleakError("battery notification failed")

    client.start_notify.side_effect = start_notify
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)

    await gatt_client.start()

    assert client.start_notify.await_count == 2
    assert "battery notification failed" in caplog.text
    assert gatt_client.get_diagnostics()["failed_characteristics"] == [
        BATTERY_LEVEL_CHAR_UUID
    ]
    await gatt_client.stop()


def test_unknown_enabled_capability_is_rejected(ble_device: BLEDevice) -> None:
    with pytest.raises(ValueError, match="Unsupported enabled capabilities"):
        GattLinkClient(ble_device, enabled_capabilities={"unknown"})


@pytest.mark.parametrize(
    ("connect_timeout", "expected_timeout"),
    [(2.0, 10.0), (12.5, 12.5)],
)
@pytest.mark.asyncio
async def test_provider_falls_back_to_initial_device_and_timeout_floor(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    connect_timeout: float,
    expected_timeout: float,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x40")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    provider = Mock(return_value=None)
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
        ble_device_provider=provider,
        connect_timeout=connect_timeout,
    )

    state = await gatt_client.poll()

    connection_args = establish.await_args
    assert connection_args is not None
    assert connection_args.args[0] is BleakClientWithServiceCache
    assert connection_args.args[0] is not None
    assert connection_args.args[1] is ble_device
    assert connection_args.kwargs["timeout"] == expected_timeout
    assert provider.call_count == 1
    assert state.sensors.battery == 64
    assert gatt_client.get_diagnostics() == {
        "mode": "poll_and_disconnect",
        "connected": False,
        "connect_attempts": 1,
        "last_error": None,
        "active_services": [BATTERY_SERVICE_UUID],
        "failed_characteristics": [],
        "last_updated": state.last_updated.isoformat(),
    }


@pytest.mark.asyncio
async def test_timeout_is_wrapped_and_recorded_in_diagnostics(
    ble_device: BLEDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(side_effect=TimeoutError("connect timed out")),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    with pytest.raises(GattTimeoutError, match="connect timed out"):
        await gatt_client.poll()

    diagnostics = gatt_client.get_diagnostics()
    assert diagnostics["connect_attempts"] == 1
    assert diagnostics["last_error"] == "connect timed out"
    assert diagnostics["connected"] is False


@pytest.mark.asyncio
async def test_device_provider_selects_latest_device_on_connection(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x40")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    replacement_device = BLEDevice("11:22:33:44:55:66", "Proxy Device", {})
    provider = Mock(return_value=replacement_device)
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
        ble_device_provider=provider,
    )

    state = await gatt_client.poll()

    assert establish.await_args is not None
    assert establish.await_args.args[1] is replacement_device
    assert state.address == replacement_device.address
    assert state.name == replacement_device.name


@pytest.mark.asyncio
async def test_poll_disconnects_even_when_payload_parsing_fails(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({TEMPERATURE_CHAR_UUID: ["read"]})
    client = client_factory(services)
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device, ConnectionMode.POLL_AND_DISCONNECT)

    with pytest.raises(GattParseError):
        await gatt_client.poll()

    assert gatt_client.discovery.characteristic_values[0].value == b""
    assert gatt_client.discovery.characteristic_values[0].parsed is None
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_gatt_services_and_raw_reads_writes_remain_available(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_READ_WRITE_CHAR_UUID: ["read", "write"]},
        service_uuids={UNKNOWN_READ_WRITE_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x00\xff")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    snapshot = await gatt_client.discover()
    value = await gatt_client.read_characteristic(UNKNOWN_READ_WRITE_CHAR_UUID)
    await gatt_client.write_characteristic(1, b"\x08\x09", response=True)

    assert snapshot.profiles == ()
    assert snapshot.services[0].uuid == UNKNOWN_SERVICE_UUID
    assert snapshot.services[0].characteristics[0].uuid == UNKNOWN_READ_WRITE_CHAR_UUID
    assert value == b"\x00\xff"
    assert gatt_client.discovery.characteristic_values[0].value == value
    assert gatt_client.state.sensors == GattSensorData()
    client.write_gatt_char.assert_awaited_once_with(
        services.get_characteristic(UNKNOWN_READ_WRITE_CHAR_UUID),
        b"\x08\x09",
        response=True,
    )
    assert client.disconnect.await_count == 3


@pytest.mark.asyncio
async def test_raw_gatt_operations_reject_unsupported_characteristics(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    with pytest.raises(ValueError, match="Unknown GATT characteristic"):
        await gatt_client.read_characteristic("0000fff3-0000-1000-8000-00805f9b34fb")
    with pytest.raises(ValueError, match="not readable"):
        await gatt_client.read_characteristic(UNKNOWN_NOTIFY_CHAR_UUID)
    with pytest.raises(ValueError, match="Unknown GATT characteristic"):
        await gatt_client.write_characteristic(
            "0000fff3-0000-1000-8000-00805f9b34fb",
            b"\x01",
            response=True,
        )
    with pytest.raises(ValueError, match="write requests"):
        await gatt_client.write_characteristic(
            UNKNOWN_NOTIFY_CHAR_UUID,
            b"\x01",
            response=True,
        )
    with pytest.raises(ValueError, match="does not support writes"):
        await gatt_client.write_characteristic(
            UNKNOWN_NOTIFY_CHAR_UUID,
            b"\x01",
            response=False,
        )
    with pytest.raises(ValueError, match="does not support writes"):
        await gatt_client.write_characteristic(
            UNKNOWN_NOTIFY_CHAR_UUID,
            b"\x01",
        )

    assert client.disconnect.await_count == 6


@pytest.mark.asyncio
async def test_raw_gatt_operations_surface_bleak_errors(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_READ_WRITE_CHAR_UUID: ["read", "write"]},
        service_uuids={UNKNOWN_READ_WRITE_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.read_gatt_char.side_effect = BleakError("raw read failed")
    client.write_gatt_char.side_effect = BleakError("raw write failed")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    with pytest.raises(BleakError, match="raw read failed"):
        await gatt_client.read_characteristic(UNKNOWN_READ_WRITE_CHAR_UUID)
    with pytest.raises(BleakError, match="raw write failed"):
        await gatt_client.write_characteristic(
            UNKNOWN_READ_WRITE_CHAR_UUID,
            b"\x01",
        )

    assert client.disconnect.await_count == 2


@pytest.mark.asyncio
async def test_invalid_parser_values_keep_raw_payloads_and_raise(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {CUSTOM_PARSER_CHARACTERISTIC_UUID: ["read"]},
        service_uuids={CUSTOM_PARSER_CHARACTERISTIC_UUID: CUSTOM_PARSER_SERVICE_UUID},
    )
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x07")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )

    class InvalidBatteryParser:
        service_uuid: ClassVar[str] = CUSTOM_PARSER_SERVICE_UUID
        characteristic_uuids: ClassVar[tuple[str, ...]] = (
            CUSTOM_PARSER_CHARACTERISTIC_UUID,
        )

        def parse_characteristic(
            self,
            characteristic_uuid: str,
            data: bytearray,
        ) -> dict[str, object]:
            return {"battery": "not-an-integer"}

    monkeypatch.setitem(
        GATT_PARSER_REGISTRY,
        CUSTOM_PARSER_SERVICE_UUID,
        InvalidBatteryParser,
    )
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
    )

    with pytest.raises(GattParseError, match="invalid value"):
        await gatt_client.poll()

    value = gatt_client.discovery.characteristic_values[0]
    assert value.value == b"\x07"
    assert value.parsed is None


@pytest.mark.asyncio
async def test_custom_parser_output_does_not_require_sensor_state_fields(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {CUSTOM_PARSER_CHARACTERISTIC_UUID: ["read"]},
        service_uuids={CUSTOM_PARSER_CHARACTERISTIC_UUID: CUSTOM_PARSER_SERVICE_UUID},
    )
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x07")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )

    class DeviceModeParser:
        service_uuid: ClassVar[str] = CUSTOM_PARSER_SERVICE_UUID
        characteristic_uuids: ClassVar[tuple[str, ...]] = (
            CUSTOM_PARSER_CHARACTERISTIC_UUID,
        )

        def parse_characteristic(
            self,
            characteristic_uuid: str,
            data: bytearray,
        ) -> dict[str, object]:
            assert characteristic_uuid == CUSTOM_PARSER_CHARACTERISTIC_UUID
            return {"device_mode": int.from_bytes(data, "little")}

    monkeypatch.setitem(
        GATT_PARSER_REGISTRY,
        CUSTOM_PARSER_SERVICE_UUID,
        DeviceModeParser,
    )
    profile = GattDeviceProfile(
        profile_id="test-custom-parser-device",
        name="Test custom parser device",
        services=(
            GattServiceDefinition(
                CUSTOM_PARSER_SERVICE_UUID,
                (GattCharacteristicDefinition(CUSTOM_PARSER_CHARACTERISTIC_UUID),),
            ),
        ),
    )
    register_gatt_profile(profile)
    gatt_client = GattLinkClient(
        ble_device,
        ConnectionMode.POLL_AND_DISCONNECT,
        enabled_capabilities={"battery"},
    )

    try:
        state = await gatt_client.poll()

        assert state.sensors == GattSensorData()
        assert gatt_client.discovery.profiles == (profile,)
        characteristic_value = gatt_client.discovery.characteristic_values[0]
        assert characteristic_value.value == b"\x07"
        assert characteristic_value.parsed == {"device_mode": 7}
    finally:
        GATT_DEVICE_PROFILE_REGISTRY.pop(profile.profile_id)


@pytest.mark.asyncio
async def test_unknown_notifications_preserve_and_deliver_raw_payloads(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()

    await gatt_client.start()
    snapshot = await gatt_client.discover()
    assert snapshot.services[0].uuid == UNKNOWN_SERVICE_UUID
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    characteristic = services.get_characteristic(UNKNOWN_NOTIFY_CHAR_UUID)
    assert characteristic is not None
    notify_callback = client.start_notify.await_args.args[1]
    await notify_callback(characteristic, bytearray(b"\x00\xff"))

    assert callback.call_args.args == (UNKNOWN_NOTIFY_CHAR_UUID, b"\x00\xff")
    value = gatt_client.discovery.characteristic_values[0]
    assert value.uuid == UNKNOWN_NOTIFY_CHAR_UUID
    assert value.value == b"\x00\xff"
    assert value.parsed is None

    await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    client.stop_notify.assert_awaited_once_with(characteristic)
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    notify_callback_after_resubscribe = client.start_notify.await_args.args[1]
    await gatt_client.stop()
    await notify_callback_after_resubscribe(characteristic, bytearray(b"\x10\x20"))

    callback.assert_called_once_with(UNKNOWN_NOTIFY_CHAR_UUID, b"\x00\xff")
    assert gatt_client.discovery.characteristic_values[0].value == b"\x00\xff"


@pytest.mark.asyncio
async def test_notification_subscriptions_validate_and_manage_callbacks(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {
            TEMPERATURE_CHAR_UUID: ["read"],
            UNKNOWN_NOTIFY_CHAR_UUID: ["notify"],
        },
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: ENVIRONMENTAL_SENSING_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    second_callback = Mock()

    with pytest.raises(ValueError, match="running PUSH client"):
        await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    await gatt_client.start()
    with pytest.raises(ValueError, match="Unknown GATT characteristic"):
        await gatt_client.start_notify(
            "0000fff3-0000-1000-8000-00805f9b34fb",
            callback,
        )
    with pytest.raises(ValueError, match="does not support notifications"):
        await gatt_client.start_notify(TEMPERATURE_CHAR_UUID, callback)

    client.is_connected = False
    with pytest.raises(GattConnectionError, match="No active BLE connection"):
        await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    client.is_connected = True

    client.start_notify.side_effect = BleakError("raw notify failed")
    with pytest.raises(BleakError, match="raw notify failed"):
        await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks

    client.start_notify.side_effect = None
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    start_count = client.start_notify.await_count
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, second_callback)
    assert client.start_notify.await_count == start_count
    with pytest.raises(ValueError, match="No notification callback registered"):
        await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, Mock())

    await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    client.stop_notify.assert_not_awaited()
    await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, second_callback)
    client.stop_notify.assert_awaited_once()
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_concurrent_notification_subscriptions_share_one_transport_subscription(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    registration_started = asyncio.Event()
    finish_registration = asyncio.Event()

    async def hold_registration(
        _characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        registration_started.set()
        await finish_registration.wait()

    client.start_notify.side_effect = hold_registration
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    first_callback = Mock()
    second_callback = Mock()
    await gatt_client.start()

    first_subscription = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, first_callback)
    )
    await registration_started.wait()

    second_start_requested = asyncio.Event()

    async def subscribe_second_callback() -> None:
        second_start_requested.set()
        await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, second_callback)

    second_subscription = asyncio.create_task(subscribe_second_callback())
    await second_start_requested.wait()
    assert client.start_notify.await_count == 1

    finish_registration.set()
    await asyncio.gather(first_subscription, second_subscription)

    notify_callback = client.start_notify.await_args.args[1]
    characteristic = services.get_characteristic(UNKNOWN_NOTIFY_CHAR_UUID)
    assert characteristic is not None
    await notify_callback(characteristic, bytearray(b"\xff"))
    first_callback.assert_called_once_with(UNKNOWN_NOTIFY_CHAR_UUID, b"\xff")
    second_callback.assert_called_once_with(UNKNOWN_NOTIFY_CHAR_UUID, b"\xff")
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_cancellation_after_transport_registration_cleans_up_and_allows_retry(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    active_subscriptions: set[str] = set()
    transport_registered = asyncio.Event()
    finish_registration = asyncio.Event()

    async def hold_registered_subscription(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        active_subscriptions.add(characteristic.uuid)
        transport_registered.set()
        await finish_registration.wait()

    async def stop_transport_subscription(
        characteristic: BleakGATTCharacteristic,
    ) -> None:
        active_subscriptions.discard(characteristic.uuid)

    client.start_notify.side_effect = hold_registered_subscription
    client.stop_notify.side_effect = stop_transport_subscription
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()

    registration = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    )
    await transport_registered.wait()
    registration.cancel()

    with pytest.raises(asyncio.CancelledError):
        await registration

    assert not active_subscriptions
    assert client.stop_notify.await_count == 1
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids

    async def successful_registration(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        active_subscriptions.add(characteristic.uuid)

    client.start_notify.side_effect = successful_registration
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert active_subscriptions == {UNKNOWN_NOTIFY_CHAR_UUID}
    assert client.start_notify.await_count == 2
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._active_notification_uuids
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_cancellation_before_transport_registration_cleans_up_and_allows_retry(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    active_subscriptions: set[str] = set()
    registration_started = asyncio.Event()
    finish_registration = asyncio.Event()

    async def hold_registration(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        registration_started.set()
        await finish_registration.wait()
        active_subscriptions.add(characteristic.uuid)

    async def stop_transport_subscription(
        characteristic: BleakGATTCharacteristic,
    ) -> None:
        active_subscriptions.discard(characteristic.uuid)

    client.start_notify.side_effect = hold_registration
    client.stop_notify.side_effect = stop_transport_subscription
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()

    registration = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    )
    await registration_started.wait()
    registration.cancel()

    with pytest.raises(asyncio.CancelledError):
        await registration

    assert not active_subscriptions
    assert client.stop_notify.await_count == 1
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids

    async def successful_registration(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        active_subscriptions.add(characteristic.uuid)

    client.start_notify.side_effect = successful_registration
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert active_subscriptions == {UNKNOWN_NOTIFY_CHAR_UUID}
    assert client.start_notify.await_count == 2
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._active_notification_uuids
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_cancelled_registration_cleanup_failure_requires_reconciliation(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    active_subscriptions: set[str] = set()
    registration_started = asyncio.Event()

    async def hold_registration(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        active_subscriptions.add(characteristic.uuid)
        registration_started.set()
        await asyncio.Event().wait()

    async def fail_cleanup(
        _characteristic: BleakGATTCharacteristic,
    ) -> None:
        raise BleakError("cleanup failed")

    client.start_notify.side_effect = hold_registration
    client.stop_notify.side_effect = fail_cleanup
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()

    registration = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    )
    await registration_started.wait()
    registration.cancel()

    with pytest.raises(asyncio.CancelledError):
        await registration

    assert active_subscriptions == {UNKNOWN_NOTIFY_CHAR_UUID}
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._uncertain_notification_uuids

    client.stop_notify.side_effect = fail_cleanup
    with pytest.raises(BleakError, match="cleanup failed"):
        await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert active_subscriptions == {UNKNOWN_NOTIFY_CHAR_UUID}
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._uncertain_notification_uuids

    async def reconcile_subscription(
        characteristic: BleakGATTCharacteristic,
    ) -> None:
        active_subscriptions.discard(characteristic.uuid)

    async def successful_registration(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        active_subscriptions.add(characteristic.uuid)

    client.stop_notify.side_effect = reconcile_subscription
    client.start_notify.side_effect = successful_registration
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert active_subscriptions == {UNKNOWN_NOTIFY_CHAR_UUID}
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._uncertain_notification_uuids
    assert client.start_notify.await_count == 2
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_cancelled_stop_notify_after_transport_success_matches_transport_state(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    active_subscriptions: set[str] = set()

    async def successful_registration(
        characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        active_subscriptions.add(characteristic.uuid)

    client.start_notify.side_effect = successful_registration
    await gatt_client.start()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    stop_calls = 0

    async def stop_then_cancel(
        characteristic: BleakGATTCharacteristic,
    ) -> None:
        nonlocal stop_calls
        stop_calls += 1
        active_subscriptions.discard(characteristic.uuid)
        if stop_calls == 1:
            raise asyncio.CancelledError

    client.stop_notify.side_effect = stop_then_cancel

    with pytest.raises(asyncio.CancelledError):
        await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert not active_subscriptions
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._uncertain_notification_uuids

    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert active_subscriptions == {UNKNOWN_NOTIFY_CHAR_UUID}
    assert client.start_notify.await_count == 2
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_stop_notify_transport_error_clears_state_after_connection_loss(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    async def lose_connection(
        _characteristic: BleakGATTCharacteristic,
    ) -> None:
        client.is_connected = False
        raise BleakError("connection lost during unsubscribe")

    client.stop_notify.side_effect = lose_connection

    with pytest.raises(BleakError, match="connection lost"):
        await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids


@pytest.mark.asyncio
async def test_stop_notify_clears_callback_when_characteristic_disappears(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    client.services.get_characteristic = Mock(return_value=None)
    await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids
    client.stop_notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconnect_keeps_connection_when_subscribed_characteristic_disappears(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first_services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    second_services = service_collection_factory({})
    first_client = client_factory(first_services)
    second_client = client_factory(second_services)
    first_client.is_connected = True
    second_client.is_connected = True
    establish = AsyncMock(side_effect=[first_client, second_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", AsyncMock())
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    disconnected_callback(first_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert gatt_client._running
    assert gatt_client._client is second_client
    assert second_client.start_notify.await_count == 0
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids
    assert "Unable to restore notification" in caplog.text
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_failed_transport_unsubscribe_preserves_callback_for_reconnect(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    first_client = client_factory(services)
    second_client = client_factory(services)
    second_client.is_connected = True
    establish = AsyncMock(side_effect=[first_client, second_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", AsyncMock())
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    await gatt_client.start()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    first_client.stop_notify.side_effect = BleakError("unsubscribe failed")

    with pytest.raises(BleakError, match="unsubscribe failed"):
        await gatt_client.stop_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    assert gatt_client._notification_callbacks[UNKNOWN_NOTIFY_CHAR_UUID] == [callback]
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._active_notification_uuids

    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    disconnected_callback(first_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert second_client.start_notify.await_count == 1
    assert UNKNOWN_NOTIFY_CHAR_UUID in gatt_client._active_notification_uuids
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_cancelled_registration_after_disconnect_is_not_restored(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    first_client = client_factory(services)
    second_client = client_factory(services)
    first_client.is_connected = True
    second_client.is_connected = True
    establish = AsyncMock(side_effect=[first_client, second_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", AsyncMock())
    gatt_client = GattLinkClient(ble_device)
    registration_started = asyncio.Event()
    finish_registration = asyncio.Event()

    async def hold_registration(
        _characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        registration_started.set()
        await finish_registration.wait()

    first_client.start_notify.side_effect = hold_registration
    callback = Mock()
    await gatt_client.start()
    registration = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    )
    await registration_started.wait()

    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    first_client.is_connected = False
    disconnected_callback(first_client)
    registration.cancel()

    with pytest.raises(asyncio.CancelledError):
        await registration

    assert first_client.stop_notify.await_count == 0
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert second_client.start_notify.await_count == 0
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_stop_during_pending_registration_cleans_stale_transport_subscription(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    client = client_factory(services)
    client.is_connected = True
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    registration_started = asyncio.Event()
    finish_registration = asyncio.Event()

    async def hold_registration(
        _characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        registration_started.set()
        await finish_registration.wait()

    client.start_notify.side_effect = hold_registration
    await gatt_client.start()
    registration = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, Mock())
    )
    await registration_started.wait()

    stopping = asyncio.create_task(gatt_client.stop())
    finish_registration.set()

    with pytest.raises(GattConnectionError, match="Lifecycle changed"):
        await registration
    await stopping

    assert client.stop_notify.await_count >= 1
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._active_notification_uuids


@pytest.mark.asyncio
async def test_stop_during_pending_registration_does_not_stop_restarted_client(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    first_client = client_factory(services)
    second_client = client_factory(services)
    first_client.is_connected = True
    second_client.is_connected = True
    establish = AsyncMock(side_effect=[first_client, second_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device)
    registration_started = asyncio.Event()
    finish_registration = asyncio.Event()
    second_initialized = asyncio.Event()
    original_initialize = gatt_client._initialize

    async def hold_first_registration(
        _characteristic: BleakGATTCharacteristic,
        _notify_callback: object,
    ) -> None:
        registration_started.set()
        await finish_registration.wait()

    async def observe_initialization(
        client: BleakClientWithServiceCache,
    ) -> None:
        await original_initialize(client)
        if client is second_client:
            second_initialized.set()

    first_client.start_notify.side_effect = hold_first_registration
    monkeypatch.setattr(gatt_client, "_initialize", observe_initialization)
    callback = Mock()
    await gatt_client.start()
    registration = asyncio.create_task(
        gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)
    )
    await registration_started.wait()

    stop_entered = asyncio.Event()
    original_stop = gatt_client.stop

    async def observed_stop() -> None:
        stop_entered.set()
        await original_stop()

    monkeypatch.setattr(gatt_client, "stop", observed_stop)
    stopping = asyncio.create_task(gatt_client.stop())
    await stop_entered.wait()
    restarting = asyncio.create_task(gatt_client.start())
    await second_initialized.wait()
    finish_registration.set()

    with pytest.raises(GattConnectionError, match="Connection changed"):
        await registration
    await asyncio.gather(stopping, restarting)

    assert gatt_client._running
    assert gatt_client._client is second_client
    assert second_client.is_connected
    assert first_client.disconnect.await_count == 1
    assert second_client.disconnect.await_count == 0
    assert UNKNOWN_NOTIFY_CHAR_UUID not in gatt_client._notification_callbacks
    assert second_client.start_notify.await_count == 0
    await original_stop()


@pytest.mark.asyncio
async def test_stale_notification_callback_cannot_update_reconnected_state(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    first_client = client_factory(services)
    second_client = client_factory(services)
    first_client.is_connected = True
    second_client.is_connected = True
    first_client.read_gatt_char.return_value = bytearray(b"\x32")
    second_client.read_gatt_char.return_value = bytearray(b"\x5a")
    establish = AsyncMock(side_effect=[first_client, second_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", AsyncMock())
    gatt_client = GattLinkClient(ble_device)

    await gatt_client.start()
    old_callback = first_client.start_notify.await_args.args[1]
    characteristic = services.get_characteristic(BATTERY_LEVEL_CHAR_UUID)
    assert characteristic is not None

    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    disconnected_callback(first_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert gatt_client.state.sensors.battery == 90
    current_value = gatt_client.discovery.characteristic_values[0].value
    assert current_value == b"\x5a"

    await old_callback(characteristic, bytearray(b"\x64"))

    assert gatt_client.state.sensors.battery == 90
    assert gatt_client.discovery.characteristic_values[0].value == current_value
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_raw_subscription_survives_repeated_reconnects_without_duplicates(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {UNKNOWN_NOTIFY_CHAR_UUID: ["notify"]},
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: UNKNOWN_SERVICE_UUID},
    )
    clients = [client_factory(services) for _ in range(3)]
    for client in clients:
        client.is_connected = True
    establish = AsyncMock(side_effect=clients)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", AsyncMock())
    gatt_client = GattLinkClient(ble_device)
    callback = Mock()
    characteristic = services.get_characteristic(UNKNOWN_NOTIFY_CHAR_UUID)
    assert characteristic is not None

    await gatt_client.start()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, callback)

    for index, (old_client, new_client) in enumerate(
        zip(clients, clients[1:], strict=False)
    ):
        disconnected_callback = establish.await_args_list[index].kwargs[
            "disconnected_callback"
        ]
        disconnected_callback(old_client)
        reconnect_task = gatt_client._reconnect_task
        assert reconnect_task is not None
        await reconnect_task

        assert new_client.start_notify.await_count == 1
        notify_callback = new_client.start_notify.await_args.args[1]
        payload = bytes((index + 1,))
        await notify_callback(characteristic, bytearray(payload))

    assert [call.args for call in callback.call_args_list] == [
        (UNKNOWN_NOTIFY_CHAR_UUID, b"\x01"),
        (UNKNOWN_NOTIFY_CHAR_UUID, b"\x02"),
    ]
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_push_starts_notifications_and_updates_state(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    state_callback = Mock()
    gatt_client = GattLinkClient(
        ble_device,
        state_callback=state_callback,
    )

    await gatt_client.start()

    characteristic = services.get_characteristic(BATTERY_LEVEL_CHAR_UUID)
    assert characteristic is not None
    client.start_notify.assert_awaited_once()
    assert gatt_client.state.sensors.battery == 50
    notify_callback = client.start_notify.await_args.args[1]
    await notify_callback(characteristic, bytearray(b"\x5a"))
    assert gatt_client.state.sensors.battery == 90
    assert state_callback.call_args.args[0] == gatt_client.state
    raw_callback = Mock()
    await gatt_client.start_notify(BATTERY_LEVEL_CHAR_UUID, raw_callback)
    await gatt_client.stop_notify(BATTERY_LEVEL_CHAR_UUID, raw_callback)
    client.stop_notify.assert_not_awaited()

    await gatt_client.stop()
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_state_callback_error_is_logged_without_interrupting_updates(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    state_callback = Mock(side_effect=RuntimeError("callback failed"))
    gatt_client = GattLinkClient(
        ble_device,
        state_callback=state_callback,
    )

    await gatt_client.start()

    characteristic = services.get_characteristic(BATTERY_LEVEL_CHAR_UUID)
    assert characteristic is not None
    notify_callback = client.start_notify.await_args.args[1]
    await notify_callback(characteristic, bytearray(b"\x5a"))

    assert gatt_client.state.sensors.battery == 90
    assert "State callback raised an exception" in caplog.text
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_malformed_notification_is_logged_without_changing_state(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device)
    await gatt_client.start()

    characteristic = services.get_characteristic(BATTERY_LEVEL_CHAR_UUID)
    assert characteristic is not None
    notify_callback = client.start_notify.await_args.args[1]
    await notify_callback(characteristic, bytearray())

    assert gatt_client.state.sensors.battery == 50
    assert "Unable to parse characteristic" in caplog.text
    await notify_callback(characteristic, bytearray(b"\x5a"))
    assert gatt_client.state.sensors.battery == 90
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_disconnect_notifies_and_reconnects_with_backoff(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory(
        {
            TEMPERATURE_CHAR_UUID: ["read", "notify"],
            UNKNOWN_NOTIFY_CHAR_UUID: ["notify"],
        },
        service_uuids={UNKNOWN_NOTIFY_CHAR_UUID: ENVIRONMENTAL_SENSING_SERVICE_UUID},
    )
    first_client = client_factory(services)
    second_client = client_factory(services)
    first_client.read_gatt_char.return_value = bytearray(struct.pack("<h", 2000))
    second_client.read_gatt_char.return_value = bytearray(struct.pack("<h", 2100))
    establish = AsyncMock(
        side_effect=[
            first_client,
            BleakError("ESP_GATT_CONN_CONN_CANCEL"),
            second_client,
        ]
    )
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    sleep = AsyncMock()
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", sleep)
    disconnect_callback = Mock(side_effect=RuntimeError("callback failed"))
    replacement_device = BLEDevice("11:22:33:44:55:66", "Proxy Device", {})
    provider = Mock(side_effect=[ble_device, replacement_device, replacement_device])
    gatt_client = GattLinkClient(
        ble_device,
        disconnect_callback=disconnect_callback,
        ble_device_provider=provider,
    )
    await gatt_client.start()
    raw_callback = Mock()
    await gatt_client.start_notify(UNKNOWN_NOTIFY_CHAR_UUID, raw_callback)

    connection_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    assert all(
        call.args[0] is BleakClientWithServiceCache
        for call in establish.await_args_list
    )
    connection_callback(first_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert disconnect_callback.call_count == 1
    assert "Disconnect callback raised an exception" in caplog.text
    assert [call.args[0] for call in sleep.await_args_list] == [2, 4]
    assert establish.await_count == 3
    assert gatt_client.state.sensors.temperature == 21.0
    assert gatt_client.state.address == replacement_device.address
    assert provider.call_count == 3
    unknown_characteristic = services.get_characteristic(UNKNOWN_NOTIFY_CHAR_UUID)
    assert unknown_characteristic is not None
    assert (
        second_client.start_notify.await_args_list[-1].args[0] is unknown_characteristic
    )
    reconnect_notification = second_client.start_notify.await_args_list[-1].args[1]
    await reconnect_notification(unknown_characteristic, bytearray(b"\xff"))
    raw_callback.assert_called_once_with(UNKNOWN_NOTIFY_CHAR_UUID, b"\xff")
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_mode_specific_methods_reject_wrong_mode(ble_device: BLEDevice) -> None:
    push_client = GattLinkClient(ble_device)
    poll_client = GattLinkClient(ble_device, ConnectionMode.POLL_AND_DISCONNECT)

    with pytest.raises(ValueError, match="POLL_AND_DISCONNECT"):
        await push_client.poll()
    with pytest.raises(ValueError, match="PUSH"):
        await poll_client.start()


@pytest.mark.asyncio
async def test_start_is_idempotent_and_stop_cancels_pending_reconnect(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    entered_sleep = asyncio.Event()

    async def hold_reconnect(_delay: int) -> None:
        entered_sleep.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "gatt_link_ble.client.asyncio.sleep",
        AsyncMock(side_effect=hold_reconnect),
    )
    gatt_client = GattLinkClient(ble_device)
    await gatt_client.start()
    await gatt_client.start()

    connection_args = establish.await_args
    assert connection_args is not None
    connection_callback = connection_args.kwargs["disconnected_callback"]
    connection_callback(client)
    await entered_sleep.wait()
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await gatt_client.stop()

    assert reconnect_task.cancelled()
    assert establish.await_count == 1


@pytest.mark.asyncio
async def test_start_cleans_up_connection_when_setup_fails(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.start_notify.side_effect = BleakError("notify failed")
    client.read_gatt_char.side_effect = BleakError("read failed")
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device)

    with pytest.raises(GattConnectionError, match="any available"):
        await gatt_client.start()

    assert not gatt_client._running
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_push_subscribes_to_indications_and_skips_unreadable_characteristics(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({TEMPERATURE_CHAR_UUID: ["indicate"]})
    client = client_factory(services)
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device)

    await gatt_client.start()

    client.start_notify.assert_awaited_once()
    client.read_gatt_char.assert_not_awaited()
    assert gatt_client.state.supported_features == frozenset({TEMPERATURE_CHAR_UUID})
    await gatt_client.stop()


@pytest.mark.asyncio
async def test_thingy_poll_updates_each_sensor_field(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory(
        {
            THINGY_TEMPERATURE_CHAR_UUID: ["read"],
            THINGY_PRESSURE_CHAR_UUID: ["read"],
            THINGY_HUMIDITY_CHAR_UUID: ["read"],
            THINGY_GAS_CHAR_UUID: ["read"],
            THINGY_COLOR_CHAR_UUID: ["read"],
        }
    )
    client = client_factory(services)
    payloads = {
        THINGY_TEMPERATURE_CHAR_UUID: bytearray(struct.pack("<bB", -13, 55)),
        THINGY_PRESSURE_CHAR_UUID: bytearray(struct.pack("<iB", 1013, 25)),
        THINGY_HUMIDITY_CHAR_UUID: bytearray(b"\x46"),
        THINGY_GAS_CHAR_UUID: bytearray(struct.pack("<HH", 500, 60)),
        THINGY_COLOR_CHAR_UUID: bytearray(struct.pack("<HHHH", 1, 2, 3, 400)),
    }

    async def read_characteristic(
        characteristic: BleakGATTCharacteristic,
    ) -> bytearray:
        return payloads[characteristic.uuid]

    client.read_gatt_char.side_effect = read_characteristic
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device, ConnectionMode.POLL_AND_DISCONNECT)

    state = await gatt_client.poll()

    assert state.sensors.temperature == -12.45
    assert state.sensors.pressure == 1013.25
    assert state.sensors.humidity == 70.0
    assert state.sensors.eco2 == 500
    assert state.sensors.tvoc == 60
    assert state.sensors.illuminance == 400


@pytest.mark.asyncio
async def test_reconnect_backoff_caps_at_sixty_seconds(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({TEMPERATURE_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(struct.pack("<h", 2000))
    establish = AsyncMock(
        side_effect=[
            client,
            *(BleakError("offline") for _ in range(6)),
        ]
    )
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    delays: list[int] = []
    gatt_client = GattLinkClient(ble_device)

    async def record_delay(delay: int) -> None:
        delays.append(delay)
        if len(delays) == 7:
            gatt_client._running = False

    monkeypatch.setattr(
        "gatt_link_ble.client.asyncio.sleep",
        AsyncMock(side_effect=record_delay),
    )
    await gatt_client.start()
    connection_args = establish.await_args
    assert connection_args is not None
    connection_callback = connection_args.kwargs["disconnected_callback"]
    connection_callback(client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert delays == [2, 4, 8, 16, 32, 60, 60]


@pytest.mark.asyncio
async def test_repeated_start_stop_uses_fresh_clients(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    first_client = client_factory(services)
    second_client = client_factory(services)
    first_client.read_gatt_char.return_value = bytearray(b"\x32")
    second_client.read_gatt_char.return_value = bytearray(b"\x5a")
    establish = AsyncMock(side_effect=[first_client, second_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device)

    await gatt_client.start()
    assert gatt_client.state.sensors.battery == 50
    await gatt_client.stop()
    await gatt_client.start()
    assert gatt_client.state.sensors.battery == 90
    await gatt_client.stop()

    assert first_client is not second_client
    assert establish.await_count == 2
    first_client.disconnect.assert_awaited_once()
    second_client.disconnect.assert_awaited_once()
    assert gatt_client._client is None
    assert gatt_client._reconnect_task is None


@pytest.mark.asyncio
async def test_cancellation_during_initial_connection_resets_client_state(
    ble_device: BLEDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection_started = asyncio.Event()
    never_resume = asyncio.Event()

    async def hold_connection(
        *_args: object,
        **_kwargs: object,
    ) -> BleakClientWithServiceCache:
        connection_started.set()
        await never_resume.wait()
        raise AssertionError("Connection unexpectedly resumed")

    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(side_effect=hold_connection),
    )
    gatt_client = GattLinkClient(ble_device)
    start_task = asyncio.create_task(gatt_client.start())
    await connection_started.wait()
    start_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await start_task

    assert not gatt_client._running
    assert gatt_client._client is None
    assert gatt_client._reconnect_task is None


@pytest.mark.asyncio
async def test_stop_during_connection_setup_disconnects_late_client(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = client_factory(service_collection_factory({}))
    connection_started = asyncio.Event()
    finish_connection = asyncio.Event()

    async def hold_connection(
        *_args: object,
        **_kwargs: object,
    ) -> BleakClientWithServiceCache:
        connection_started.set()
        await finish_connection.wait()
        return client

    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(side_effect=hold_connection),
    )
    gatt_client = GattLinkClient(ble_device)
    start_task = asyncio.create_task(gatt_client.start())
    await connection_started.wait()

    await gatt_client.stop()
    finish_connection.set()
    await start_task

    assert not gatt_client._running
    assert gatt_client._client is None
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_during_initialization_keeps_connection_closed(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({MANUFACTURER_NAME_CHAR_UUID: ["read"]})
    client = client_factory(services)
    metadata_read_started = asyncio.Event()
    finish_metadata_read = asyncio.Event()

    async def hold_metadata_read(
        _characteristic: BleakGATTCharacteristic,
    ) -> bytearray:
        metadata_read_started.set()
        await finish_metadata_read.wait()
        return bytearray(b"Nordic")

    client.read_gatt_char.side_effect = hold_metadata_read
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    start_task = asyncio.create_task(gatt_client.start())
    await metadata_read_started.wait()

    await gatt_client.stop()
    finish_metadata_read.set()
    await start_task

    assert not gatt_client._running
    assert gatt_client._client is None
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_start_cannot_replace_client_after_stop_and_restart(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({})
    old_client = client_factory(services)
    current_client = client_factory(services)
    first_connection_started = asyncio.Event()
    finish_first_connection = asyncio.Event()
    connection_count = 0

    async def connect(
        *_args: object,
        **_kwargs: object,
    ) -> BleakClientWithServiceCache:
        nonlocal connection_count
        connection_count += 1
        if connection_count == 1:
            first_connection_started.set()
            await finish_first_connection.wait()
            return old_client
        return current_client

    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(side_effect=connect),
    )
    gatt_client = GattLinkClient(ble_device)
    old_start = asyncio.create_task(gatt_client.start())
    await first_connection_started.wait()

    await gatt_client.stop()
    await gatt_client.start()
    assert gatt_client._client is current_client

    finish_first_connection.set()
    await old_start

    assert gatt_client._running
    assert gatt_client._client is current_client
    old_client.disconnect.assert_awaited_once()
    await gatt_client.stop()
    current_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_cancels_pending_reconnect_connection(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    first_client = client_factory(services)
    first_client.read_gatt_char.return_value = bytearray(b"\x32")
    connection_started = asyncio.Event()
    never_resume = asyncio.Event()
    connection_count = 0

    async def connect(
        *_args: object,
        **_kwargs: object,
    ) -> BleakClientWithServiceCache:
        nonlocal connection_count
        connection_count += 1
        if connection_count == 1:
            return first_client
        connection_started.set()
        await never_resume.wait()
        raise AssertionError("Reconnect unexpectedly resumed")

    establish = AsyncMock(side_effect=connect)
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr(
        "gatt_link_ble.client.asyncio.sleep",
        AsyncMock(return_value=None),
    )
    gatt_client = GattLinkClient(ble_device)
    await gatt_client.start()

    assert establish.await_args_list[0].kwargs["disconnected_callback"] is not None
    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    disconnected_callback(first_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await connection_started.wait()
    await gatt_client.stop()

    assert reconnect_task.cancelled()
    assert establish.await_count == 2
    assert gatt_client._client is None
    assert gatt_client._reconnect_task is None


@pytest.mark.asyncio
async def test_reconnect_retries_repeated_timeouts_without_stale_client(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({TEMPERATURE_CHAR_UUID: ["read", "notify"]})
    first_client = client_factory(services)
    recovered_client = client_factory(services)
    first_client.read_gatt_char.return_value = bytearray(struct.pack("<h", 2000))
    recovered_client.read_gatt_char.return_value = bytearray(struct.pack("<h", 2100))
    establish = AsyncMock(
        side_effect=[
            first_client,
            GattTimeoutError("first reconnect timed out"),
            GattTimeoutError("second reconnect timed out"),
            recovered_client,
        ]
    )
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    sleep = AsyncMock()
    monkeypatch.setattr("gatt_link_ble.client.asyncio.sleep", sleep)
    gatt_client = GattLinkClient(ble_device)
    await gatt_client.start()

    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    disconnected_callback(first_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_task

    assert [call.args[0] for call in sleep.await_args_list] == [2, 4, 8]
    assert establish.await_count == 4
    assert gatt_client._client is recovered_client
    assert gatt_client.state.sensors.temperature == 21.0
    await gatt_client.stop()

    assert recovered_client.disconnect.await_count == 1
    assert gatt_client._client is None
    assert gatt_client._reconnect_task is None


@pytest.mark.asyncio
async def test_stop_clears_client_when_disconnect_raises(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    client.disconnect.side_effect = RuntimeError("stop disconnect failed")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)
    await gatt_client.start()

    with pytest.raises(RuntimeError, match="stop disconnect failed"):
        await gatt_client.stop()

    assert not gatt_client._running
    assert gatt_client._client is None
    assert gatt_client._reconnect_task is None
    client.disconnect.assert_awaited_once()
    await gatt_client.stop()
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_preserves_setup_error_when_disconnect_cleanup_fails(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    client = client_factory(services)
    client.start_notify.side_effect = BleakError("notify failed")
    client.read_gatt_char.side_effect = BleakError("read failed")
    client.disconnect.side_effect = RuntimeError("cleanup disconnect failed")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device)

    with pytest.raises(GattConnectionError, match="any available"):
        await gatt_client.start()

    assert not gatt_client._running
    assert gatt_client._client is None
    client.disconnect.assert_awaited_once()
    assert "Error cleaning up client after failed start" in caplog.text


@pytest.mark.asyncio
async def test_poll_clears_client_when_disconnect_raises(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    client.disconnect.side_effect = RuntimeError("poll disconnect failed")
    monkeypatch.setattr(
        "gatt_link_ble.client.establish_connection",
        AsyncMock(return_value=client),
    )
    gatt_client = GattLinkClient(ble_device, ConnectionMode.POLL_AND_DISCONNECT)

    with pytest.raises(RuntimeError, match="poll disconnect failed"):
        await gatt_client.poll()

    assert gatt_client._client is None
    assert not gatt_client.get_diagnostics()["connected"]
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_finishes_cleanup_when_cancelled_during_reconnect_shutdown(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read", "notify"]})
    initial_client = client_factory(services)
    reconnect_client = client_factory(services)
    initial_client.read_gatt_char.return_value = bytearray(b"\x32")
    reconnect_client.read_gatt_char.return_value = bytearray(b"\x5a")
    establish = AsyncMock(side_effect=[initial_client, reconnect_client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    monkeypatch.setattr(
        "gatt_link_ble.client.asyncio.sleep",
        AsyncMock(return_value=None),
    )
    gatt_client = GattLinkClient(ble_device)
    original_initialize = gatt_client._initialize
    reconnect_initializing = asyncio.Event()
    reconnect_cancelled = asyncio.Event()

    async def hold_reconnect_initialization(
        client: BleakClientWithServiceCache,
    ) -> None:
        if client is reconnect_client:
            reconnect_initializing.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                reconnect_cancelled.set()
                await asyncio.Future()
        else:
            await original_initialize(client)

    monkeypatch.setattr(gatt_client, "_initialize", hold_reconnect_initialization)
    await gatt_client.start()
    disconnected_callback = establish.await_args_list[0].kwargs["disconnected_callback"]
    disconnected_callback(initial_client)
    reconnect_task = gatt_client._reconnect_task
    assert reconnect_task is not None
    await reconnect_initializing.wait()

    stop_task = asyncio.create_task(gatt_client.stop())
    await reconnect_cancelled.wait()
    stop_task.cancel()

    await stop_task

    assert reconnect_task.cancelled()
    assert not stop_task.cancelled()
    assert not gatt_client._running
    assert gatt_client._client is None
    assert gatt_client._reconnect_task is None
    reconnect_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_diagnostics_clear_connection_error_after_successful_poll(
    ble_device: BLEDevice,
    client_factory: ClientFactory,
    service_collection_factory: ServiceCollectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = service_collection_factory({BATTERY_LEVEL_CHAR_UUID: ["read"]})
    client = client_factory(services)
    client.read_gatt_char.return_value = bytearray(b"\x32")
    establish = AsyncMock(side_effect=[BleakError("adapter unavailable"), client])
    monkeypatch.setattr("gatt_link_ble.client.establish_connection", establish)
    gatt_client = GattLinkClient(ble_device, ConnectionMode.POLL_AND_DISCONNECT)

    with pytest.raises(GattConnectionError, match="adapter unavailable"):
        await gatt_client.poll()

    failed_diagnostics = gatt_client.get_diagnostics()
    assert failed_diagnostics["connect_attempts"] == 1
    assert failed_diagnostics["last_error"] == "adapter unavailable"
    assert not failed_diagnostics["connected"]

    state = await gatt_client.poll()

    recovered_diagnostics = gatt_client.get_diagnostics()
    assert state.sensors.battery == 50
    assert recovered_diagnostics["connect_attempts"] == 2
    assert recovered_diagnostics["last_error"] is None
    assert not recovered_diagnostics["connected"]
    client.disconnect.assert_awaited_once()
