"""Immutable public data models."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType

from bleak.uuids import normalize_uuid_str


class ConnectionMode(StrEnum):
    """How the client maintains its BLE connection."""

    PUSH = "push"
    POLL_AND_DISCONNECT = "poll_and_disconnect"


@dataclass(frozen=True)
class DeviceMetadata:
    """Device Information Service values."""

    manufacturer: str | None = None
    model: str | None = None
    firmware_revision: str | None = None
    hardware_revision: str | None = None


@dataclass(frozen=True)
class GattSensorData:
    """Values parsed from supported GATT sensor characteristics."""

    temperature: float | None = None
    humidity: float | None = None
    pressure: float | None = None
    eco2: int | None = None
    tvoc: int | None = None
    battery: int | None = None
    illuminance: int | None = None
    heart_rate: int | None = None


@dataclass(frozen=True)
class GattDeviceState:
    """Immutable snapshot of a BLE device and its parsed values."""

    address: str
    name: str | None = None
    metadata: DeviceMetadata = field(default_factory=DeviceMetadata)
    sensors: GattSensorData = field(default_factory=GattSensorData)
    supported_features: frozenset[str] = frozenset()
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class GattCharacteristicDefinition:
    """Characteristic UUID declared by a device profile."""

    uuid: str
    required: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "uuid", normalize_uuid_str(self.uuid))


@dataclass(frozen=True)
class GattServiceDefinition:
    """Service and characteristic signature declared by a device profile."""

    uuid: str
    characteristics: tuple[GattCharacteristicDefinition, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "uuid", normalize_uuid_str(self.uuid))
        characteristics = tuple(self.characteristics)
        uuids = [characteristic.uuid for characteristic in characteristics]
        if len(uuids) != len(set(uuids)):
            raise ValueError(f"Duplicate characteristic in service {self.uuid}")
        object.__setattr__(self, "characteristics", characteristics)


@dataclass(frozen=True)
class GattDeviceProfile:
    """Optional device identity and supported GATT service signature."""

    profile_id: str
    name: str
    services: tuple[GattServiceDefinition, ...]
    device_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.profile_id.strip():
            raise ValueError("profile_id must not be empty")
        if not self.name.strip():
            raise ValueError("name must not be empty")
        services = tuple(self.services)
        if not services:
            raise ValueError("A device profile must declare at least one service")
        service_uuids = [service.uuid for service in services]
        if len(service_uuids) != len(set(service_uuids)):
            raise ValueError("A device profile cannot declare duplicate services")
        object.__setattr__(self, "services", services)
        object.__setattr__(self, "device_names", tuple(self.device_names))


@dataclass(frozen=True)
class GattCharacteristicInfo:
    """Discovered GATT characteristic metadata."""

    uuid: str
    service_uuid: str
    handle: int
    properties: frozenset[str]
    description: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "uuid", normalize_uuid_str(self.uuid))
        object.__setattr__(self, "service_uuid", normalize_uuid_str(self.service_uuid))
        object.__setattr__(self, "properties", frozenset(self.properties))


@dataclass(frozen=True)
class GattServiceInfo:
    """Discovered GATT service and its characteristics."""

    uuid: str
    handle: int
    characteristics: tuple[GattCharacteristicInfo, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "uuid", normalize_uuid_str(self.uuid))
        object.__setattr__(self, "characteristics", tuple(self.characteristics))


@dataclass(frozen=True)
class GattCharacteristicValue:
    """Raw characteristic bytes and optional parser output."""

    uuid: str
    service_uuid: str
    handle: int
    value: bytes
    parsed: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "uuid", normalize_uuid_str(self.uuid))
        object.__setattr__(self, "service_uuid", normalize_uuid_str(self.service_uuid))
        object.__setattr__(self, "value", bytes(self.value))
        if self.parsed is not None:
            object.__setattr__(
                self,
                "parsed",
                MappingProxyType(dict(self.parsed)),
            )


@dataclass(frozen=True)
class GattDiscoverySnapshot:
    """Framework-independent discovery and raw-value snapshot for any BLE device."""

    address: str
    name: str | None
    services: tuple[GattServiceInfo, ...] = ()
    profiles: tuple[GattDeviceProfile, ...] = ()
    characteristic_values: tuple[GattCharacteristicValue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "services", tuple(self.services))
        object.__setattr__(self, "profiles", tuple(self.profiles))
        object.__setattr__(
            self,
            "characteristic_values",
            tuple(self.characteristic_values),
        )
