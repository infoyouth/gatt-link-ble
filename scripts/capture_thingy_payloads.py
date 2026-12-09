"""Capture raw Thingy:52 and standard GATT characteristic payloads."""

import argparse
import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypedDict

from bleak import BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from gatt_link_ble.const import (
    BATTERY_LEVEL_CHAR_UUID,
    FIRMWARE_REVISION_CHAR_UUID,
    HARDWARE_REVISION_CHAR_UUID,
    MANUFACTURER_NAME_CHAR_UUID,
    MODEL_NUMBER_CHAR_UUID,
    THINGY_COLOR_CHAR_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
)

_READ_UUIDS = (
    BATTERY_LEVEL_CHAR_UUID,
    MANUFACTURER_NAME_CHAR_UUID,
    MODEL_NUMBER_CHAR_UUID,
    FIRMWARE_REVISION_CHAR_UUID,
    HARDWARE_REVISION_CHAR_UUID,
)
_NOTIFY_UUIDS = (
    BATTERY_LEVEL_CHAR_UUID,
    THINGY_TEMPERATURE_CHAR_UUID,
    THINGY_PRESSURE_CHAR_UUID,
    THINGY_HUMIDITY_CHAR_UUID,
    THINGY_GAS_CHAR_UUID,
    THINGY_COLOR_CHAR_UUID,
)
_CAPTURE_UUIDS = (*_READ_UUIDS, *(_NOTIFY_UUIDS[1:]))


class _CharacteristicPayload(TypedDict, total=False):
    read: str
    notification: str


class _CaptureError(TypedDict):
    characteristic_uuid: str
    operation: str
    error: str


async def _capture(
    device: BLEDevice,
    duration: float,
) -> dict[str, object]:
    client = await establish_connection(
        BleakClientWithServiceCache,
        device,
        device.name or device.address,
        max_attempts=3,
    )
    payloads: dict[str, _CharacteristicPayload] = {uuid: {} for uuid in _CAPTURE_UUIDS}
    errors: list[_CaptureError] = []
    missing_characteristics: list[str] = []
    subscriptions_started: list[str] = []

    try:
        characteristics: dict[str, BleakGATTCharacteristic] = {}
        for uuid in _CAPTURE_UUIDS:
            characteristic = client.services.get_characteristic(uuid)
            if characteristic is None:
                missing_characteristics.append(uuid)
            else:
                characteristics[uuid] = characteristic

        for uuid in _READ_UUIDS:
            characteristic = characteristics.get(uuid)
            if characteristic is None:
                continue
            if "read" not in characteristic.properties:
                errors.append(
                    {
                        "characteristic_uuid": uuid,
                        "operation": "read",
                        "error": "Characteristic does not support reads",
                    }
                )
                continue
            try:
                data = await client.read_gatt_char(characteristic)
            except BleakError as err:
                errors.append(
                    {
                        "characteristic_uuid": uuid,
                        "operation": "read",
                        "error": str(err),
                    }
                )
            else:
                payloads[uuid]["read"] = bytes(data).hex(" ")

        for uuid in _NOTIFY_UUIDS:
            characteristic = characteristics.get(uuid)
            if characteristic is None:
                continue
            if not {"notify", "indicate"}.intersection(characteristic.properties):
                if uuid != BATTERY_LEVEL_CHAR_UUID:
                    errors.append(
                        {
                            "characteristic_uuid": uuid,
                            "operation": "subscribe",
                            "error": "Characteristic does not support notifications",
                        }
                    )
                continue
            try:
                await client.start_notify(
                    characteristic,
                    _notification_handler(uuid, payloads),
                )
            except BleakError as err:
                errors.append(
                    {
                        "characteristic_uuid": uuid,
                        "operation": "subscribe",
                        "error": str(err),
                    }
                )
            else:
                subscriptions_started.append(uuid)

        if subscriptions_started:
            await asyncio.sleep(duration)
    finally:
        await client.disconnect()

    return {
        "source": "live BLE read/notification capture",
        "captured_at": datetime.now(UTC).isoformat(),
        "duration_seconds": duration,
        "payloads": payloads,
        "subscriptions_started": subscriptions_started,
        "missing_characteristics": missing_characteristics,
        "errors": errors,
    }


def _notification_handler(
    uuid: str,
    payloads: dict[str, _CharacteristicPayload],
) -> Callable[[BleakGATTCharacteristic, bytearray], None]:
    def handle_notification(
        _characteristic: BleakGATTCharacteristic,
        data: bytearray,
    ) -> None:
        payload = payloads[uuid]
        if "notification" not in payload:
            payload["notification"] = bytes(data).hex(" ")

    return handle_notification


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", help="BLE address of the Thingy:52")
    parser.add_argument(
        "--scan-timeout",
        type=float,
        default=10.0,
        help="scan duration in seconds (default: 10)",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=15.0,
        help="seconds to collect notifications (default: 15)",
    )
    args = parser.parse_args()
    if args.scan_timeout <= 0 or args.duration <= 0:
        parser.error("--scan-timeout and --duration must be greater than zero")
    return args


async def _run(args: argparse.Namespace) -> None:
    device = await BleakScanner.find_device_by_address(
        args.address,
        timeout=args.scan_timeout,
    )
    if device is None:
        raise SystemExit(f"No BLE device found at {args.address}")

    capture = await _capture(device, args.duration)
    print(json.dumps(capture, indent=2, sort_keys=True))


def main() -> None:
    """Scan, capture one payload per characteristic, and print JSON."""
    asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    main()
