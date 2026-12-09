"""Stream parsed sensor updates from the Nordic Thingy named MyT."""

import asyncio

from bleak import BleakScanner

from gatt_link_ble import GattLinkClient

_DEVICE_NAME = "MyT"
_SCAN_TIMEOUT_SECONDS = 10.0


async def _run() -> None:
    devices = await BleakScanner.discover(timeout=_SCAN_TIMEOUT_SECONDS)
    device = next(
        (candidate for candidate in devices if candidate.name == _DEVICE_NAME),
        None,
    )
    if device is None:
        raise SystemExit(f"No BLE device named {_DEVICE_NAME!r} found")

    client = GattLinkClient(device, state_callback=print)
    await client.start()
    try:
        await asyncio.Event().wait()
    finally:
        await client.stop()


def main() -> None:
    """Find the Thingy and print sensor updates until interrupted."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
