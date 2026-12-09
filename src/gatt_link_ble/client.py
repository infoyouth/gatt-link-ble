"""Asynchronous BLE GATT client."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import fields, replace
from datetime import UTC, datetime
from math import isfinite
from typing import Any, TypedDict

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from .const import DEVICE_INFORMATION_SERVICE_UUID
from .exceptions import GattConnectionError, GattParseError, GattTimeoutError
from .models import (
    ConnectionMode,
    DeviceMetadata,
    GattCharacteristicInfo,
    GattCharacteristicValue,
    GattDeviceState,
    GattDiscoverySnapshot,
    GattSensorData,
    GattServiceInfo,
)
from .parsers import DeviceInfoParser
from .parsers.base import BaseGattParser, normalize_uuid
from .profiles import get_profiles_for_services
from .registry import (
    get_characteristics_for_capabilities,
    get_parsers_for_services,
)

_LOGGER = logging.getLogger(__name__)

type BleDeviceSource = BLEDevice | Callable[[], BLEDevice]
type BleDeviceProvider = Callable[[], BLEDevice | None]
type StateCallback = Callable[[GattDeviceState], None]
type DisconnectCallback = Callable[[], None]
type GattCharacteristicSelector = str | int
type GattNotificationCallback = Callable[[str, bytes], None]
type _BleakNotificationHandler = Callable[
    [BleakGATTCharacteristic, bytearray],
    Awaitable[None],
]


class _SensorUpdates(TypedDict, total=False):
    temperature: float | None
    humidity: float | None
    pressure: float | None
    eco2: int | None
    tvoc: int | None
    battery: int | None
    illuminance: int | None
    heart_rate: int | None


class GattLinkClient:
    """Discover and communicate with GATT devices with optional sensor parsing."""

    def __init__(
        self,
        ble_device: BleDeviceSource,
        mode: ConnectionMode = ConnectionMode.PUSH,
        *,
        name: str | None = None,
        state_callback: StateCallback | None = None,
        disconnect_callback: DisconnectCallback | None = None,
        enabled_capabilities: set[str] | None = None,
        ble_device_provider: BleDeviceProvider | None = None,
        connect_timeout: float = 10.0,
    ) -> None:
        self._name_was_provided = name is not None
        if isinstance(ble_device, BLEDevice):
            initial_ble_device = ble_device
            legacy_ble_device_provider: BleDeviceProvider | None = None
        else:
            initial_ble_device = ble_device()
            legacy_ble_device_provider = ble_device

        if not isfinite(connect_timeout) or connect_timeout <= 0:
            raise ValueError("connect_timeout must be finite and greater than zero")

        self._initial_ble_device = initial_ble_device
        self._ble_device = initial_ble_device
        self._ble_device_provider = (
            ble_device_provider
            if ble_device_provider is not None
            else legacy_ble_device_provider
        )
        self.mode = mode
        self.name = name or initial_ble_device.name or initial_ble_device.address
        self._connect_timeout = max(connect_timeout, 10.0)
        self._state_callback = state_callback
        self._disconnect_callback = disconnect_callback
        valid_capabilities = {field.name for field in fields(GattSensorData)}
        if enabled_capabilities is not None:
            unknown_capabilities = enabled_capabilities - valid_capabilities
            if unknown_capabilities:
                raise ValueError(
                    f"Unsupported enabled capabilities: {sorted(unknown_capabilities)}"
                )
        self._enabled_capabilities = (
            None if enabled_capabilities is None else frozenset(enabled_capabilities)
        )
        self._state = GattDeviceState(
            address=self._ble_device.address,
            name=self._ble_device.name,
        )
        self._client: BleakClientWithServiceCache | None = None
        self._parsers: tuple[BaseGattParser, ...] = ()
        self._parser_by_characteristic: dict[str, BaseGattParser] = {}
        self._metadata_loaded = False
        self._running = False
        self._lifecycle_generation = 0
        self._reconnect_task: asyncio.Task[None] | None = None
        self._attempted_characteristics: set[str] = set()
        self._successful_characteristics: set[str] = set()
        self._failed_characteristics: set[str] = set()
        self._connect_attempts = 0
        self._last_error: str | None = None
        self._active_services: tuple[str, ...] = ()
        self._services: tuple[GattServiceInfo, ...] = ()
        self._raw_characteristic_values: dict[int, GattCharacteristicValue] = {}
        self._active_notification_uuids: set[str] = set()
        self._uncertain_notification_uuids: set[str] = set()
        self._notification_lock = asyncio.Lock()
        self._notification_callbacks: dict[
            str,
            list[GattNotificationCallback],
        ] = {}

    @property
    def state(self) -> GattDeviceState:
        """Return the latest immutable device state."""
        return self._state

    @property
    def discovery(self) -> GattDiscoverySnapshot:
        """Return the latest generic discovery and raw-value snapshot."""
        return GattDiscoverySnapshot(
            address=self._state.address,
            name=self._state.name,
            services=self._services,
            profiles=get_profiles_for_services(
                self._services,
                device_name=self._state.name,
            ),
            characteristic_values=tuple(
                self._raw_characteristic_values[handle]
                for handle in sorted(self._raw_characteristic_values)
            ),
        )

    def get_diagnostics(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of connection diagnostics."""
        return {
            "mode": self.mode.value,
            "connected": bool(self._client is not None and self._client.is_connected),
            "connect_attempts": self._connect_attempts,
            "last_error": self._last_error,
            "active_services": list(self._active_services),
            "failed_characteristics": sorted(self._failed_characteristics),
            "last_updated": self._state.last_updated.isoformat(),
        }

    async def start(self) -> None:
        """Connect and start notifications in PUSH mode."""
        if self.mode is not ConnectionMode.PUSH:
            raise ValueError("start() is only available in PUSH mode")
        if self._running:
            return

        self._lifecycle_generation += 1
        generation = self._lifecycle_generation
        self._running = True
        client: BleakClientWithServiceCache | None = None
        client_published = False
        succeeded = False
        try:
            client = await self._establish_connection(self._on_disconnect)
            if not self._running or generation != self._lifecycle_generation:
                return
            self._client = client
            client_published = True
            await self._initialize(client)
            if not self._running or generation != self._lifecycle_generation:
                return
            if self._client is not client:
                succeeded = True
                return
            await self._start_notifications(client)
            if not self._running or generation != self._lifecycle_generation:
                return
            if self._client is not client:
                succeeded = True
                return
            await self._read_sensor_values(client, ignore_parse_errors=True)
            if not self._running or generation != self._lifecycle_generation:
                return
            if self._client is not client:
                succeeded = True
                return
            self._raise_if_all_characteristics_failed()
            succeeded = True
        finally:
            if not succeeded:
                if generation == self._lifecycle_generation:
                    self._running = False
                    if self._client is client:
                        self._client = None
                if client is not None and (
                    not client_published or generation == self._lifecycle_generation
                ):
                    try:
                        await client.disconnect()
                    except Exception:
                        _LOGGER.warning(
                            "Error cleaning up client after failed start",
                            exc_info=True,
                        )

    async def stop(self) -> None:
        """Stop notifications and prevent automatic reconnection."""
        self._lifecycle_generation += 1
        generation = self._lifecycle_generation
        self._running = False
        client = self._client
        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            try:
                await reconnect_task
            except asyncio.CancelledError:
                pass

        async with self._notification_lock:
            if generation == self._lifecycle_generation:
                if self._client is client:
                    self._client = None
                self._active_notification_uuids.clear()
                self._uncertain_notification_uuids.clear()
            if client is not None:
                await client.disconnect()

    async def poll(self) -> GattDeviceState:
        """Connect, read available characteristics, and disconnect."""
        if self.mode is not ConnectionMode.POLL_AND_DISCONNECT:
            raise ValueError("poll() is only available in POLL_AND_DISCONNECT mode")

        client = await self._establish_connection()
        self._client = client
        try:
            await self._initialize(client)
            await self._read_sensor_values(client, ignore_parse_errors=False)
            self._raise_if_all_characteristics_failed()
            return self._state
        finally:
            if self._client is client:
                self._client = None
            await client.disconnect()

    async def discover(self) -> GattDiscoverySnapshot:
        """Connect if needed and return discovered services and raw values."""
        async with self._using_client():
            return self.discovery

    async def read_characteristic(
        self,
        characteristic: GattCharacteristicSelector,
    ) -> bytes:
        """Read a characteristic by UUID or discovered handle, preserving its bytes."""
        async with self._using_client() as client:
            target = client.services.get_characteristic(characteristic)
            if target is None:
                raise ValueError(f"Unknown GATT characteristic: {characteristic}")
            if "read" not in target.properties:
                raise ValueError(f"Characteristic {target.uuid} is not readable")
            try:
                data = await client.read_gatt_char(target)
            except BleakError as err:
                self._record_characteristic_failure(target.uuid, "read", err)
                raise
            self._record_characteristic_success(target.uuid)
            self._record_characteristic_value(target, data)
            return bytes(data)

    async def write_characteristic(
        self,
        characteristic: GattCharacteristicSelector,
        data: bytes,
        *,
        response: bool | None = None,
    ) -> None:
        """Write raw bytes to a characteristic by UUID or discovered handle."""
        async with self._using_client() as client:
            target = client.services.get_characteristic(characteristic)
            if target is None:
                raise ValueError(f"Unknown GATT characteristic: {characteristic}")
            properties = target.properties
            if response is True and "write" not in properties:
                raise ValueError(
                    f"Characteristic {target.uuid} does not support write requests"
                )
            if response is False and not (
                "write" in properties or "write-without-response" in properties
            ):
                raise ValueError(
                    f"Characteristic {target.uuid} does not support writes"
                )
            if response is None and not (
                "write" in properties or "write-without-response" in properties
            ):
                raise ValueError(
                    f"Characteristic {target.uuid} does not support writes"
                )
            try:
                await client.write_gatt_char(target, data, response=response)
            except BleakError as err:
                self._record_characteristic_failure(target.uuid, "write", err)
                raise
            self._record_characteristic_success(target.uuid)

    @asynccontextmanager
    async def _using_client(self) -> AsyncIterator[BleakClientWithServiceCache]:
        client = self._client
        if client is not None and client.is_connected:
            yield client
            return

        self._client = None
        client = await self._establish_connection()
        self._client = client
        try:
            await self._initialize(client)
            yield client
        finally:
            if self._client is client:
                self._client = None
            await client.disconnect()

    async def start_notify(
        self,
        characteristic_uuid: str,
        callback: GattNotificationCallback,
    ) -> None:
        """Subscribe to raw values for any discovered notify/indicate characteristic."""
        normalized_uuid = normalize_uuid(characteristic_uuid)
        async with self._notification_lock:
            if self.mode is not ConnectionMode.PUSH or not self._running:
                raise ValueError("start_notify() requires a running PUSH client")
            client = self._client
            if client is None or not client.is_connected:
                raise GattConnectionError("No active BLE connection")
            generation = self._lifecycle_generation

            target = client.services.get_characteristic(normalized_uuid)
            if target is None:
                raise ValueError(f"Unknown GATT characteristic: {characteristic_uuid}")
            if not ({"notify", "indicate"} & set(target.properties)):
                raise ValueError(
                    f"Characteristic {normalized_uuid} does not support notifications"
                )
            callbacks = self._notification_callbacks.setdefault(normalized_uuid, [])
            if callback in callbacks:
                return
            callbacks.append(callback)
            if normalized_uuid in self._uncertain_notification_uuids:
                try:
                    await client.stop_notify(target)
                except asyncio.CancelledError:
                    self._remove_notification_callback(normalized_uuid, callback)
                    raise
                except Exception:
                    self._remove_notification_callback(normalized_uuid, callback)
                    raise
                self._uncertain_notification_uuids.discard(normalized_uuid)
            if normalized_uuid not in self._active_notification_uuids:
                try:
                    await client.start_notify(
                        target,
                        self._make_notification_handler(client),
                    )
                except asyncio.CancelledError:
                    self._remove_notification_callback(normalized_uuid, callback)
                    cleanup_succeeded = False
                    if client is self._client and client.is_connected:
                        cleanup_succeeded = (
                            await self._cleanup_notification_registration(
                                client,
                                target,
                                normalized_uuid,
                            )
                        )
                    if not cleanup_succeeded:
                        self._uncertain_notification_uuids.add(normalized_uuid)
                        _LOGGER.warning(
                            "Unable to confirm cleanup of cancelled notification "
                            "registration for %s",
                            normalized_uuid,
                        )
                    else:
                        self._uncertain_notification_uuids.discard(normalized_uuid)
                    if self._client is client:
                        self._active_notification_uuids.discard(normalized_uuid)
                    raise
                except Exception:
                    connection_was_lost = (
                        generation == self._lifecycle_generation
                        and self._running
                        and (client is not self._client or not client.is_connected)
                    )
                    if not connection_was_lost:
                        self._remove_notification_callback(normalized_uuid, callback)
                    if self._client is client:
                        self._active_notification_uuids.discard(normalized_uuid)
                    raise

                if client is not self._client or not client.is_connected:
                    self._remove_notification_callback(normalized_uuid, callback)
                    if self._client is client:
                        self._active_notification_uuids.discard(normalized_uuid)
                    raise GattConnectionError(
                        "Connection changed while registering notification for "
                        f"{normalized_uuid}"
                    )
                if generation != self._lifecycle_generation or not self._running:
                    self._remove_notification_callback(normalized_uuid, callback)
                    if client is self._client:
                        self._active_notification_uuids.discard(normalized_uuid)
                    if client is self._client and client.is_connected:
                        try:
                            await client.stop_notify(target)
                        except BleakError:
                            _LOGGER.warning(
                                "Unable to clean up stale notification registration "
                                "for %s",
                                normalized_uuid,
                                exc_info=True,
                            )
                    raise GattConnectionError(
                        "Lifecycle changed while registering notification for "
                        f"{normalized_uuid}"
                    )
                self._active_notification_uuids.add(normalized_uuid)

    async def stop_notify(
        self,
        characteristic_uuid: str,
        callback: GattNotificationCallback,
    ) -> None:
        """Unsubscribe a raw notification callback."""
        normalized_uuid = normalize_uuid(characteristic_uuid)
        async with self._notification_lock:
            callbacks = self._notification_callbacks.get(normalized_uuid)
            if callbacks is None or callback not in callbacks:
                raise ValueError(
                    f"No notification callback registered for {normalized_uuid}"
                )
            if len(callbacks) > 1:
                self._remove_notification_callback(normalized_uuid, callback)
                return
            if normalized_uuid in self._parser_by_characteristic:
                self._remove_notification_callback(normalized_uuid, callback)
                return
            client = self._client
            if (
                client is not None
                and client.is_connected
                and normalized_uuid in self._active_notification_uuids
            ):
                target = client.services.get_characteristic(normalized_uuid)
                if target is not None:
                    try:
                        await client.stop_notify(target)
                    except asyncio.CancelledError:
                        self._remove_notification_callback(normalized_uuid, callback)
                        if self._client is client:
                            self._active_notification_uuids.discard(normalized_uuid)
                        cleanup_succeeded = (
                            await self._cleanup_notification_registration(
                                client,
                                target,
                                normalized_uuid,
                            )
                        )
                        if cleanup_succeeded:
                            self._uncertain_notification_uuids.discard(normalized_uuid)
                        elif client is self._client:
                            self._uncertain_notification_uuids.add(normalized_uuid)
                        raise
                    except Exception:
                        if client is not self._client or not client.is_connected:
                            self._remove_notification_callback(
                                normalized_uuid,
                                callback,
                            )
                            if self._client is client:
                                self._active_notification_uuids.discard(normalized_uuid)
                        raise
                    self._remove_notification_callback(normalized_uuid, callback)
                    if self._client is client:
                        self._active_notification_uuids.discard(normalized_uuid)
                        self._uncertain_notification_uuids.discard(normalized_uuid)
                    return
            self._remove_notification_callback(normalized_uuid, callback)
            if self._client is client:
                self._active_notification_uuids.discard(normalized_uuid)

    async def _cleanup_notification_registration(
        self,
        client: BleakClientWithServiceCache,
        characteristic: BleakGATTCharacteristic,
        characteristic_uuid: str,
    ) -> bool:
        cleanup_task = asyncio.create_task(client.stop_notify(characteristic))
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                _LOGGER.warning(
                    "Cleanup of notification registration for %s was cancelled",
                    characteristic_uuid,
                )
                return False
            except Exception:
                _LOGGER.warning(
                    "Error cleaning up notification registration for %s",
                    characteristic_uuid,
                    exc_info=True,
                )
                return False
        except Exception:
            _LOGGER.warning(
                "Error cleaning up notification registration for %s",
                characteristic_uuid,
                exc_info=True,
            )
            return False
        return True

    def _remove_notification_callback(
        self,
        characteristic_uuid: str,
        callback: GattNotificationCallback,
    ) -> None:
        callbacks = self._notification_callbacks.get(characteristic_uuid)
        if callbacks is None or callback not in callbacks:
            return
        callbacks.remove(callback)
        if not callbacks:
            self._notification_callbacks.pop(characteristic_uuid, None)

    async def _establish_connection(
        self,
        disconnected_callback: (
            Callable[[BleakClientWithServiceCache], None] | None
        ) = None,
    ) -> BleakClientWithServiceCache:
        self._connect_attempts += 1
        try:
            device = self._resolve_ble_device()
        except Exception as err:
            self._last_error = str(err)
            raise GattConnectionError(f"Unable to resolve BLE device: {err}") from err

        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                self.name,
                disconnected_callback=disconnected_callback,
                max_attempts=3,
                timeout=self._connect_timeout,
            )
        except TimeoutError as err:
            self._last_error = str(err)
            raise GattTimeoutError(
                f"Timed out connecting to {device.address}: {err}"
            ) from err
        except BleakError as err:
            self._last_error = str(err)
            raise GattConnectionError(
                f"Unable to connect to {device.address}: {err}"
            ) from err
        self._last_error = None
        return client

    async def _initialize(self, client: BleakClientWithServiceCache) -> None:
        self._attempted_characteristics.clear()
        self._successful_characteristics.clear()
        self._failed_characteristics.clear()
        self._active_notification_uuids.clear()
        self._uncertain_notification_uuids.clear()
        self._services = tuple(
            GattServiceInfo(
                uuid=service.uuid,
                handle=service.handle,
                characteristics=tuple(
                    GattCharacteristicInfo(
                        uuid=characteristic.uuid,
                        service_uuid=service.uuid,
                        handle=characteristic.handle,
                        properties=frozenset(characteristic.properties),
                        description=characteristic.description or "",
                    )
                    for characteristic in service.characteristics
                ),
            )
            for service in client.services.services.values()
        )
        characteristics_by_handle = {
            characteristic.handle: (characteristic.uuid, characteristic.service_uuid)
            for service in self._services
            for characteristic in service.characteristics
        }
        self._raw_characteristic_values = {
            handle: value
            for handle, value in self._raw_characteristic_values.items()
            if characteristics_by_handle.get(handle) == (value.uuid, value.service_uuid)
        }
        self._active_services = tuple(
            sorted(
                normalize_uuid(service.uuid)
                for service in client.services.services.values()
            )
        )
        self._parsers = get_parsers_for_services(
            service.uuid for service in client.services.services.values()
        )
        self._parser_by_characteristic = {
            normalize_uuid(char_uuid): parser
            for parser in self._parsers
            if not isinstance(parser, DeviceInfoParser)
            for char_uuid in get_characteristics_for_capabilities(
                parser,
                self._enabled_capabilities,
            )
        }
        supported_features = frozenset(
            normalize_uuid(char_uuid)
            for parser in self._parsers
            if not isinstance(parser, DeviceInfoParser)
            for char_uuid in parser.characteristic_uuids
            if client.services.get_characteristic(char_uuid) is not None
        )
        self._set_state(replace(self._state, supported_features=supported_features))

        if not self._metadata_loaded:
            await self._read_device_metadata(client)

    async def _read_device_metadata(
        self,
        client: BleakClientWithServiceCache,
    ) -> None:
        parser = next(
            (
                item
                for item in self._parsers
                if item.service_uuid == DEVICE_INFORMATION_SERVICE_UUID
            ),
            None,
        )
        if parser is None:
            self._metadata_loaded = True
            return

        values: dict[str, str] = {}
        for char_uuid in parser.characteristic_uuids:
            characteristic = client.services.get_characteristic(char_uuid)
            if characteristic is None or "read" not in characteristic.properties:
                continue
            try:
                data = await client.read_gatt_char(characteristic)
            except BleakError as err:
                self._record_characteristic_failure(char_uuid, "read", err)
                continue
            self._record_characteristic_success(char_uuid)
            self._record_characteristic_value(characteristic, data)
            parsed = parser.parse_characteristic(char_uuid, data)
            for field_name, value in parsed.items():
                if not isinstance(value, str):
                    raise GattParseError(
                        f"Device metadata parser returned a non-string {field_name}"
                    )
                values[field_name] = value
            self._record_characteristic_value(characteristic, data, parsed)

        current = self._state.metadata
        metadata = DeviceMetadata(
            manufacturer=values.get("manufacturer", current.manufacturer),
            model=values.get("model", current.model),
            firmware_revision=values.get(
                "firmware_revision",
                current.firmware_revision,
            ),
            hardware_revision=values.get(
                "hardware_revision",
                current.hardware_revision,
            ),
        )
        self._set_state(replace(self._state, metadata=metadata))
        self._metadata_loaded = True

    async def _start_notifications(
        self,
        client: BleakClientWithServiceCache,
    ) -> None:
        async with self._notification_lock:
            notification_handler = self._make_notification_handler(client)
            for parser in self._parsers:
                if isinstance(parser, DeviceInfoParser):
                    continue
                for char_uuid in get_characteristics_for_capabilities(
                    parser,
                    self._enabled_capabilities,
                ):
                    if (
                        not self._running
                        or self._client is not client
                        or not client.is_connected
                    ):
                        return
                    normalized_uuid = normalize_uuid(char_uuid)
                    if normalized_uuid in self._active_notification_uuids:
                        continue
                    characteristic = client.services.get_characteristic(char_uuid)
                    if characteristic is None:
                        continue
                    properties = characteristic.properties
                    if "notify" not in properties and "indicate" not in properties:
                        continue
                    try:
                        await client.start_notify(
                            characteristic,
                            notification_handler,
                        )
                    except BleakError as err:
                        self._record_characteristic_failure(
                            char_uuid,
                            "notify",
                            err,
                        )
                        continue
                    if (
                        not self._running
                        or self._client is not client
                        or not client.is_connected
                    ):
                        return
                    self._active_notification_uuids.add(normalized_uuid)
                    self._record_characteristic_success(char_uuid)

            for char_uuid in self._notification_callbacks:
                if (
                    not self._running
                    or self._client is not client
                    or not client.is_connected
                ):
                    return
                if char_uuid in self._active_notification_uuids:
                    continue
                characteristic = client.services.get_characteristic(char_uuid)
                if characteristic is None or not (
                    {"notify", "indicate"} & set(characteristic.properties)
                ):
                    _LOGGER.warning(
                        "Unable to restore notification for characteristic %s",
                        char_uuid,
                    )
                    continue
                try:
                    await client.start_notify(characteristic, notification_handler)
                except BleakError as err:
                    self._record_characteristic_failure(char_uuid, "notify", err)
                    continue
                if (
                    not self._running
                    or self._client is not client
                    or not client.is_connected
                ):
                    return
                self._active_notification_uuids.add(char_uuid)
                self._record_characteristic_success(char_uuid)

    async def _read_sensor_values(
        self,
        client: BleakClientWithServiceCache,
        *,
        ignore_parse_errors: bool,
    ) -> None:
        for parser in self._parsers:
            if isinstance(parser, DeviceInfoParser):
                continue
            for char_uuid in get_characteristics_for_capabilities(
                parser,
                self._enabled_capabilities,
            ):
                characteristic = client.services.get_characteristic(char_uuid)
                if characteristic is None or "read" not in characteristic.properties:
                    continue
                try:
                    data = await client.read_gatt_char(characteristic)
                except BleakError as err:
                    self._record_characteristic_failure(char_uuid, "read", err)
                    continue
                self._record_characteristic_success(char_uuid)
                self._parse_and_update(
                    parser,
                    characteristic,
                    data,
                    ignore_parse_errors=ignore_parse_errors,
                )

    def _record_characteristic_value(
        self,
        characteristic: BleakGATTCharacteristic,
        data: bytearray | bytes,
        parsed: dict[str, object] | None = None,
    ) -> None:
        self._raw_characteristic_values[characteristic.handle] = (
            GattCharacteristicValue(
                uuid=characteristic.uuid,
                service_uuid=characteristic.service_uuid,
                handle=characteristic.handle,
                value=bytes(data),
                parsed=parsed,
            )
        )

    def _record_characteristic_success(self, char_uuid: str) -> None:
        normalized_uuid = normalize_uuid(char_uuid)
        self._attempted_characteristics.add(normalized_uuid)
        self._successful_characteristics.add(normalized_uuid)

    def _record_characteristic_failure(
        self,
        char_uuid: str,
        operation: str,
        error: BleakError,
    ) -> None:
        normalized_uuid = normalize_uuid(char_uuid)
        self._attempted_characteristics.add(normalized_uuid)
        self._failed_characteristics.add(normalized_uuid)
        self._last_error = str(error)
        _LOGGER.warning(
            "Unable to %s characteristic %s; continuing with remaining "
            "characteristics: %s",
            operation,
            normalized_uuid,
            error,
        )

    def _raise_if_all_characteristics_failed(self) -> None:
        if self._attempted_characteristics and not self._successful_characteristics:
            raise GattConnectionError(
                "Unable to read or subscribe to any available GATT characteristics"
            )

    def _parse_and_update(
        self,
        parser: BaseGattParser,
        characteristic: BleakGATTCharacteristic,
        data: bytearray,
        *,
        ignore_parse_errors: bool,
    ) -> None:
        char_uuid = normalize_uuid(characteristic.uuid)
        self._record_characteristic_value(characteristic, data)
        try:
            parsed = parser.parse_characteristic(char_uuid, data)
            if not isinstance(parsed, dict):
                raise GattParseError("Parser did not return a mapping")
            sensor_fields = {field.name for field in fields(GattSensorData)}
            updates: _SensorUpdates = {}
            for field_name, value in parsed.items():
                if field_name not in sensor_fields:
                    continue
                if field_name == "temperature" and (
                    isinstance(value, float) or value is None
                ):
                    updates["temperature"] = value
                elif field_name == "humidity" and (
                    isinstance(value, float) or value is None
                ):
                    updates["humidity"] = value
                elif field_name == "pressure" and (
                    isinstance(value, float) or value is None
                ):
                    updates["pressure"] = value
                elif field_name == "eco2" and (isinstance(value, int) or value is None):
                    updates["eco2"] = value
                elif field_name == "tvoc" and (isinstance(value, int) or value is None):
                    updates["tvoc"] = value
                elif field_name == "battery" and (
                    isinstance(value, int) or value is None
                ):
                    updates["battery"] = value
                elif field_name == "illuminance" and (
                    isinstance(value, int) or value is None
                ):
                    updates["illuminance"] = value
                elif field_name == "heart_rate" and (
                    isinstance(value, int) or value is None
                ):
                    updates["heart_rate"] = value
                else:
                    raise GattParseError(
                        f"Parser returned invalid value for sensor field {field_name}"
                    )
            sensors = replace(self._state.sensors, **updates)
            self._record_characteristic_value(characteristic, data, parsed)
        except GattParseError:
            if not ignore_parse_errors:
                raise
            _LOGGER.warning(
                "Unable to parse characteristic %s; retaining previous state",
                char_uuid,
                exc_info=True,
            )
            return

        self._set_state(
            replace(
                self._state,
                sensors=sensors,
                last_updated=datetime.now(UTC),
            )
        )

    def _make_notification_handler(
        self,
        client: BleakClientWithServiceCache,
    ) -> _BleakNotificationHandler:
        async def handle_notification(
            characteristic: BleakGATTCharacteristic,
            data: bytearray,
        ) -> None:
            await self._on_notification(client, characteristic, data)

        return handle_notification

    async def _on_notification(
        self,
        client: BleakClientWithServiceCache,
        characteristic: BleakGATTCharacteristic,
        data: bytearray,
    ) -> None:
        if not self._running or client is not self._client or not client.is_connected:
            return
        char_uuid = normalize_uuid(characteristic.uuid)
        self._record_characteristic_value(characteristic, data)
        parser = self._parser_by_characteristic.get(char_uuid)
        if parser is not None and not isinstance(parser, DeviceInfoParser):
            self._parse_and_update(
                parser,
                characteristic,
                data,
                ignore_parse_errors=True,
            )
        for callback in tuple(self._notification_callbacks.get(char_uuid, ())):
            try:
                callback(char_uuid, bytes(data))
            except Exception:
                _LOGGER.exception(
                    "Notification callback for %s raised an exception",
                    char_uuid,
                )

    def _set_state(self, state: GattDeviceState) -> None:
        self._state = state
        if self._state_callback is not None:
            try:
                self._state_callback(state)
            except Exception:
                _LOGGER.exception("State callback raised an exception")

    def _on_disconnect(self, client: BleakClientWithServiceCache) -> None:
        if not self._running or client is not self._client:
            return
        self._client = None
        self._active_notification_uuids.clear()
        self._uncertain_notification_uuids.clear()
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self) -> None:
        if self._disconnect_callback is not None:
            try:
                self._disconnect_callback()
            except Exception:
                _LOGGER.exception("Disconnect callback raised an exception")

        delay = 2
        while self._running:
            await asyncio.sleep(delay)
            if not self._running:
                return

            client: BleakClientWithServiceCache | None = None
            try:
                client = await self._establish_connection(self._on_disconnect)
                if not self._running:
                    try:
                        await client.disconnect()
                    except Exception:
                        _LOGGER.debug(
                            "Error disconnecting client after reconnect was stopped",
                            exc_info=True,
                        )
                    return
                self._client = client
                await self._initialize(client)
                await self._start_notifications(client)
                await self._read_sensor_values(client, ignore_parse_errors=True)
                self._raise_if_all_characteristics_failed()
                return
            except (BleakError, GattConnectionError, GattParseError):
                if client is not None:
                    if self._client is client:
                        self._client = None
                    try:
                        await client.disconnect()
                    except Exception:
                        _LOGGER.warning(
                            "Error cleaning up failed reconnect client",
                            exc_info=True,
                        )
                _LOGGER.warning(
                    "Unable to reconnect to %s; retrying in %s seconds",
                    self._ble_device.address,
                    min(delay * 2, 60),
                    exc_info=True,
                )
                delay = min(delay * 2, 60)

    def _resolve_ble_device(self) -> BLEDevice:
        provided_device = (
            self._ble_device_provider()
            if self._ble_device_provider is not None
            else None
        )
        self._ble_device = (
            provided_device if provided_device is not None else self._initial_ble_device
        )
        if not self._name_was_provided:
            self.name = self._ble_device.name or self._ble_device.address

        if (
            self._state.address != self._ble_device.address
            or self._state.name != self._ble_device.name
        ):
            if self._state.address != self._ble_device.address:
                self._services = ()
                self._raw_characteristic_values.clear()
            self._set_state(
                replace(
                    self._state,
                    address=self._ble_device.address,
                    name=self._ble_device.name,
                )
            )
        return self._ble_device
