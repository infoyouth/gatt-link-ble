# gatt-link-ble

[![CI](https://github.com/infoyouth/gatt-link-ble/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/infoyouth/gatt-link-ble/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/gatt-link-ble)](https://pypi.org/project/gatt-link-ble/)
[![License](https://img.shields.io/pypi/l/gatt-link-ble)](https://github.com/infoyouth/gatt-link-ble/blob/main/LICENSE)

An asynchronous, framework-independent Python library for discovering BLE GATT
services, decoding sensor values, and receiving device-state updates.

The package owns BLE transport and parsing. It has no Home Assistant, MQTT, or
UI-framework dependencies.

## Requirements and installation

- Python 3.14.2 through 3.15.x
- BLE adapter and a BLE device; a registered profile or parser is optional

Install from PyPI:

```shell
python -m pip install gatt-link-ble
```

## Poll once

```python
import asyncio

from bleak import BleakScanner

from gatt_link_ble import ConnectionMode, GattLinkClient


async def main() -> None:
    address = "AA:BB:CC:DD:EE:FF"
    device = await BleakScanner.find_device_by_address(address, timeout=10)
    if device is None:
        raise RuntimeError(f"BLE device not found: {address}")

    client = GattLinkClient(device, mode=ConnectionMode.POLL_AND_DISCONNECT)
    state = await client.poll()
    print(state)


asyncio.run(main())
```

## Receive push updates

```python
import asyncio

from bleak import BleakScanner

from gatt_link_ble import GattLinkClient


async def main() -> None:
    address = "AA:BB:CC:DD:EE:FF"
    device = await BleakScanner.find_device_by_address(address, timeout=10)
    if device is None:
        raise RuntimeError(f"BLE device not found: {address}")

    client = GattLinkClient(device, state_callback=print)
    await client.start()
    try:
        await asyncio.Event().wait()
    finally:
        await client.stop()


asyncio.run(main())
```

`PUSH` keeps the connection open, sends an initial state after connecting, and
reconnects after unexpected disconnects. `POLL_AND_DISCONNECT` reads available
characteristics once and disconnects before returning.

## Supported profiles

The parsers below are implemented in this library. Parser and fixture coverage
does not imply that a profile has been validated against physical hardware.

| Profile | Service UUID | Characteristics |
| --- | --- | --- |
| Battery Service | `0x180F` | Battery Level `0x2A19` |
| Heart Rate Service | `0x180D` | Heart Rate Measurement `0x2A37` |
| Device Information | `0x180A` | Manufacturer `0x2A29`, Model `0x2A24`, Firmware `0x2A26`, Hardware `0x2A27` |
| Environmental Sensing | `0x181A` | Temperature `0x2A6E`, Humidity `0x2A6F`, Pressure `0x2A6D` |
| Nordic Thingy:52 profile | `ef680200-9b35-4933-9b10-52ffa9740042` | Temperature, pressure, humidity, eCO2, TVOC, color/illuminance |

Parsed values are available through the immutable `GattDeviceState`,
`DeviceMetadata`, and `GattSensorData` models.

## Generic discovery and raw GATT access

Profiles and parsers are optional. `await client.discover()` returns services
and characteristic metadata; `read_characteristic`, `write_characteristic`,
and PUSH-mode notification methods provide generic raw GATT access. Raw bytes
remain available in `client.discovery` when a parser is missing or cannot
decode a payload. Profiles match verified service/characteristic signatures;
the only built-in device profile is Nordic Thingy:52. Profiles and parsers are
independent: a profile adds identity matching, while a parser decodes known
payloads. Either may be registered without the other, and neither is needed for
generic discovery or raw access. Parser registrations are process-wide and
keyed by service UUID; registering a second parser for the same service raises
`ValueError`. Add support without changing `GattLinkClient`.

## Hardware validation

The Nordic Thingy:52 is the only device physically validated so far. Recorded
live payloads cover its Thingy Environment characteristics and Battery Level.
The standard Heart Rate and Environmental Sensing parsers, and Device
Information decoding, have automated test coverage; no separate physical
validation is claimed for those profiles or for Thingy:53, Thingy:91, or other
BLE devices. The Thingy:52 capture did not expose readable Device Information
characteristics.

## Public API and selective capabilities

The public API includes `GattLinkClient`, `ConnectionMode`, generic discovery
and profile models, `GattDeviceState`, `GattSensorData`, `DeviceMetadata`,
`BaseGattParser`, `register_gatt_parser`, `register_gatt_profile`,
`get_profiles_for_services`, `GattLinkError`, `GattConnectionError`,
`GattTimeoutError`, and `GattParseError`.

By default, the client enables all supported sensor characteristics. Pass
`enabled_capabilities` to limit sensor reads and notifications to the fields
your application uses:

```python
client = GattLinkClient(
    device,
    enabled_capabilities={"temperature", "humidity", "battery"},
)
```

Supported capability names are `temperature`, `humidity`, `pressure`, `eco2`,
`tvoc`, `battery`, `illuminance`, and `heart_rate`. `None` enables all
capabilities; an empty set disables sensor I/O. Device Information is read
independently when available.

For devices whose `BLEDevice` changes during proxy handoffs, pass a provider.
Returning `None` falls back to the original device. `connect_timeout` is
enforced with a minimum of 10 seconds:

```python
client = GattLinkClient(
    device,
    ble_device_provider=get_latest_ble_device,
    connect_timeout=10.0,
)
```

Each connection attempt creates a fresh `BleakClientWithServiceCache`.
`get_diagnostics()` returns a snapshot containing the connection mode and
status, connection-attempt count, latest error, active
services, failed characteristic UUIDs, and the state's ISO-8601 `last_updated`
timestamp. `connect_attempts` counts connection attempts, including attempts
that fail while resolving the current BLE device:

```python
print(client.get_diagnostics())
```

## 0.7.x API stability and notifications

Names exported by `gatt_link_ble` and documented client methods are the
supported public API. The 0.7.x line preserves their names, signatures, and
documented behavior in patch releases; additive changes are compatible.
Breaking changes will be called out in release notes and reserved for a new
minor release. Private members and registry implementation details are not
stable API.

In PUSH mode, `start_notify(uuid, callback)` registers a callback receiving the
normalized characteristic UUID and raw `bytes`. Repeating a registration or
adding another callback for the same characteristic shares one transport
subscription. `stop_notify(uuid, callback)` removes only that callback; the
transport subscription stops when no user callback or built-in parser needs
it. User subscriptions are restored after an unexpected disconnect when the
characteristic is still available. Registration errors are raised, while
exceptions from user callbacks are logged and isolated.

`stop()` disconnects and disables automatic reconnection. User callback
registrations remain configured for a later explicit `start()`; call
`stop_notify()` to remove one. Use `stop()` in a `finally` block to close the
transport cleanly.

## Inspect a device

The hardware diagnostic script lists nearby devices and, when passed an
address, dumps raw bytes from readable characteristics:

```shell
uv run python scripts/live_scan.py
uv run python scripts/live_scan.py AA:BB:CC:DD:EE:FF --timeout 10
```

The output may include MAC addresses or other personal identifiers; redact
them before sharing it publicly.

## Development

```shell
uv sync --locked --all-groups
uv run ruff check .
uv run mypy src tests
uv run pytest
uv build
```

Tests use mocked BLE clients and GATT services; no hardware is needed.
`ARCHITECTURE.md` is a local implementation guide and is intentionally not
included in the public repository.
