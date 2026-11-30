# gatt-link-ble

[![CI](https://github.com/infoyouth/gatt-link-ble/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/infoyouth/gatt-link-ble/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/gatt-link-ble)](https://pypi.org/project/gatt-link-ble/)
[![License](https://img.shields.io/pypi/l/gatt-link-ble)](https://github.com/infoyouth/gatt-link-ble/blob/main/LICENSE)

**Connect to BLE GATT devices from Python.** Discover services, read and write
characteristics, and receive parsed updates—with raw data available even when
the device is unknown.

Framework-independent, built on Bleak, and requires no device profile to
connect or explore.

## Install

Python 3.14.2–3.15.x:

```shell
python -m pip install gatt-link-ble
```

## Quick start

```python
import asyncio

from bleak import BleakScanner
from gatt_link_ble import ConnectionMode, GattLinkClient


async def main() -> None:
    device = await BleakScanner.find_device_by_address(
        "AA:BB:CC:DD:EE:FF", timeout=10
    )
    if device is None:
        raise RuntimeError("BLE device not found")

    client = GattLinkClient(device, mode=ConnectionMode.POLL_AND_DISCONNECT)
    state = await client.poll()
    print(state)


asyncio.run(main())
```

Use `ConnectionMode.PUSH` with `await client.start()` for ongoing updates, and
`await client.stop()` when finished.

## Works with unknown devices

Discover services and characteristics, read or write raw values, and subscribe
to notifications without registering a profile or parser. Raw payloads remain
available through `client.discovery`; unknown characteristics are not assigned
invented meanings, units, or types.

Built-in parsers cover Battery, Heart Rate, Device Information, Environmental
Sensing, and Nordic Thingy:52 data. Add a profile for device identification or
a parser for known payloads independently; neither requires changes to the
generic client. `BaseGattParser`, `register_gatt_parser`, and
`register_gatt_profile` are public extension points.

## Notifications and compatibility

In PUSH mode, `start_notify(uuid, callback)` delivers the normalized UUID and
raw `bytes`. Callbacks share a single transport subscription per characteristic;
user subscriptions are restored after reconnect when the characteristic is
available. Use `stop_notify(uuid, callback)` to unsubscribe. User callback
registrations remain configured across `stop()` and an explicit later `start()`.

The 0.7.x public API preserves documented names, signatures, and behavior in
patch releases. Private members are not stable API.

## Device validation

Nordic Thingy:52 is the only device physically validated by this project.
Other built-in parsers have automated tests, but are not claimed as
hardware-validated. BLE access requires a compatible adapter and device.

## Development

Run checks with `uv sync --locked --all-groups`, then `uv run ruff check .`,
`uv run mypy src tests`, and `uv run pytest`. Tests use mocked BLE transports;
no hardware is needed.
