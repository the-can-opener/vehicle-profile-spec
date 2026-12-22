"""Compressed columnar protobuf telemetry codec and .vts/.zip container I/O."""

from __future__ import annotations

import hashlib
import io
import json
import math
import struct
import zipfile
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO

from google.protobuf.message import DecodeError

from . import telemetry_pb2
from .catalog import load_catalog, numeric_limits
from .codec import check_constraints

VTS_MAGIC = b"VTS1"
FINGERPRINT_VERSION = b"VTD1"
FLAG_RAW = 0x00
FLAG_ZLIB = 0x01
ZIP_MAGIC = b"PK\x03\x04"

_MAX_SINT64 = (1 << 63) - 1
_MIN_SINT64 = -(1 << 63)
_MAX_UINT32 = (1 << 32) - 1
_MIN_QUANT_EXPONENT = -18
_MAX_QUANT_EXPONENT = 18


@dataclass(frozen=True)
class StreamLimits:
    """Hard resource bounds enforced on both encode and decode."""

    max_frame_bytes: int = 32 * 1024
    max_signals: int = 256
    max_samples_per_series: int = 256
    max_string_bytes: int = 128
    allow_compression: bool = False


EMBEDDED_LIMITS = StreamLimits(
    max_frame_bytes=32 * 1024,
    max_signals=256,
    max_samples_per_series=256,
    max_string_bytes=128,
    allow_compression=False,
)

FILE_LIMITS = StreamLimits(
    max_frame_bytes=4 * 1024 * 1024,
    max_signals=4096,
    max_samples_per_series=65536,
    max_string_bytes=1024,
    allow_compression=True,
)


class TelemetryError(ValueError):
    """Raised when telemetry encoding, decoding, or validation fails."""


class NameKind(StrEnum):
    PROPERTY = "property"
    QUERY = "query"


class ValueKind(StrEnum):
    BOOL = "bool"
    INT = "int"
    UINT = "uint"
    FLOAT = "float"
    STRING = "string"


class Acquisition(StrEnum):
    SIGNAL = "signal"
    QUERY = "query"
    STATIC = "static"
    HOST = "host"


class Quality(StrEnum):
    VALID = "valid"
    STALE = "stale"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


_NAME_KIND_TO_PB = {
    NameKind.PROPERTY: telemetry_pb2.NAME_KIND_PROPERTY,
    NameKind.QUERY: telemetry_pb2.NAME_KIND_QUERY,
}
_PB_TO_NAME_KIND = {v: k for k, v in _NAME_KIND_TO_PB.items()}

_VALUE_KIND_TO_PB = {
    ValueKind.BOOL: telemetry_pb2.VALUE_KIND_BOOL,
    ValueKind.INT: telemetry_pb2.VALUE_KIND_INT,
    ValueKind.UINT: telemetry_pb2.VALUE_KIND_UINT,
    ValueKind.FLOAT: telemetry_pb2.VALUE_KIND_FLOAT,
    ValueKind.STRING: telemetry_pb2.VALUE_KIND_STRING,
}
_PB_TO_VALUE_KIND = {v: k for k, v in _VALUE_KIND_TO_PB.items()}

_ACQUISITION_TO_PB = {
    Acquisition.SIGNAL: telemetry_pb2.ACQUISITION_SIGNAL,
    Acquisition.QUERY: telemetry_pb2.ACQUISITION_QUERY,
    Acquisition.STATIC: telemetry_pb2.ACQUISITION_STATIC,
    Acquisition.HOST: telemetry_pb2.ACQUISITION_HOST,
}
_PB_TO_ACQUISITION = {v: k for k, v in _ACQUISITION_TO_PB.items()}

_QUALITY_TO_PB = {
    Quality.VALID: telemetry_pb2.QUALITY_VALID,
    Quality.STALE: telemetry_pb2.QUALITY_STALE,
    Quality.INVALID: telemetry_pb2.QUALITY_INVALID,
    Quality.UNAVAILABLE: telemetry_pb2.QUALITY_UNAVAILABLE,
}
_PB_TO_QUALITY = {v: k for k, v in _QUALITY_TO_PB.items()}


def _decimal_parts(value: Decimal) -> tuple[int, int]:
    """Return (coefficient, exponent) with trailing zeros stripped; 0 -> (0, 0)."""
    norm = value.normalize()
    if norm == 0:
        return 0, 0
    sign, digits, exp = norm.as_tuple()
    assert isinstance(exp, int)
    coefficient = 0
    for digit in digits:
        coefficient = coefficient * 10 + digit
    if sign:
        coefficient = -coefficient
    return coefficient, exp


@dataclass(frozen=True)
class Quantization:
    """Fixed-point decimal affine grid: (origin + step * scale) * 10^exponent.

    origin and scale are integers in units of 10^exponent.
    """

    origin: int = 0
    scale: int = 1
    exponent: int = 0

    def __post_init__(self) -> None:
        if (
            type(self.origin) is not int
            or type(self.scale) is not int
            or type(self.exponent) is not int
        ):
            raise TelemetryError("quantization fields must be integers")
        if not (_MIN_SINT64 <= self.origin <= _MAX_SINT64):
            raise TelemetryError("quantization origin out of sint64 range")
        if not (0 < self.scale <= _MAX_SINT64):
            raise TelemetryError("quantization scale must be in [1, 2^63-1]")
        if not (_MIN_QUANT_EXPONENT <= self.exponent <= _MAX_QUANT_EXPONENT):
            raise TelemetryError(
                f"quantization exponent must be in [{_MIN_QUANT_EXPONENT}, {_MAX_QUANT_EXPONENT}]"
            )

    @classmethod
    def from_decimal(
        cls,
        origin: int | float | Decimal | str = 0,
        scale: int | float | Decimal | str = 1,
    ) -> Quantization:
        if type(origin) is bool or type(scale) is bool:
            raise TelemetryError("quantization origin and scale must be numeric")
        try:
            d_origin = origin if isinstance(origin, Decimal) else Decimal(str(origin))
            d_scale = scale if isinstance(scale, Decimal) else Decimal(str(scale))
        except InvalidOperation as exc:
            raise TelemetryError("quantization origin and scale must be valid decimals") from exc
        if not d_origin.is_finite() or not d_scale.is_finite() or d_scale <= 0:
            raise TelemetryError("quantization scale must be finite and positive")

        origin_coeff, origin_exp = _decimal_parts(d_origin)
        scale_coeff, scale_exp = _decimal_parts(d_scale)
        if origin_coeff == 0:
            exp = scale_exp
            grid_origin = 0
            grid_scale = scale_coeff
        else:
            exp = min(origin_exp, scale_exp)
            grid_origin = origin_coeff * (10 ** (origin_exp - exp))
            grid_scale = scale_coeff * (10 ** (scale_exp - exp))
        return cls(origin=grid_origin, scale=grid_scale, exponent=exp)

    @property
    def origin_decimal(self) -> Decimal:
        return Decimal(self.origin) * (Decimal(10) ** self.exponent)

    @property
    def scale_decimal(self) -> Decimal:
        return Decimal(self.scale) * (Decimal(10) ** self.exponent)


@dataclass(frozen=True)
class Constraints:
    min: float | None = None
    max: float | None = None
    step: float | None = None

    def __post_init__(self) -> None:
        if self.min is not None and not math.isfinite(self.min):
            raise TelemetryError("constraints min must be finite")
        if self.max is not None and not math.isfinite(self.max):
            raise TelemetryError("constraints max must be finite")
        if self.step is not None and (not math.isfinite(self.step) or self.step <= 0):
            raise TelemetryError("constraints step must be finite and positive")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise TelemetryError("constraints min cannot exceed max")

    def as_dict(self) -> dict[str, float]:
        result: dict[str, float] = {}
        if self.min is not None:
            result["min"] = self.min
        if self.max is not None:
            result["max"] = self.max
        if self.step is not None:
            result["step"] = self.step
        return result


@dataclass(frozen=True)
class SignalSpec:
    id: int
    name: str
    name_kind: NameKind = NameKind.PROPERTY
    unit: str = ""
    value_kind: ValueKind = ValueKind.FLOAT
    source: str = ""
    acquisition: Acquisition = Acquisition.SIGNAL
    clock_domain: str = "host-utc"
    quantization: Quantization | None = None
    constraints: Constraints | None = None
    max_age_ms: int = 0


@dataclass(frozen=True)
class Dictionary:
    vehicle_id: str
    signals: tuple[SignalSpec, ...]
    profile_id: str = ""
    profile_version: str = ""
    vss_release: str = "6.1"
    fingerprint: bytes = b""

    def __post_init__(self) -> None:
        seen_ids: set[int] = set()
        for spec in self.signals:
            if spec.id in seen_ids:
                raise TelemetryError(f"duplicate signal id: {spec.id}")
            seen_ids.add(spec.id)
        expected = compute_fingerprint(
            self.vehicle_id,
            self.signals,
            self.profile_id,
            self.profile_version,
            self.vss_release,
        )
        if not self.fingerprint:
            object.__setattr__(self, "fingerprint", expected)
        elif self.fingerprint != expected:
            raise TelemetryError("dictionary fingerprint does not match canonical contents")

    def by_id(self, signal_id: int) -> SignalSpec:
        for spec in self.signals:
            if spec.id == signal_id:
                return spec
        raise TelemetryError(f"unknown signal id: {signal_id}")

    def resolve_signal(self, name: str, source: str = "") -> SignalSpec:
        exact = [s for s in self.signals if s.name == name and (not source or s.source == source)]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise TelemetryError(f"ambiguous signal {name!r}; specify source")
        by_name = [s for s in self.signals if s.name == name]
        if len(by_name) == 1 and not source:
            return by_name[0]
        raise TelemetryError(f"signal not found in dictionary: {name!r} (source={source!r})")


@dataclass(frozen=True)
class Observation:
    name: str
    received_at_ms: int
    value: bool | int | float | str | None = None
    quality: Quality = Quality.VALID
    name_kind: NameKind = NameKind.PROPERTY
    unit: str = ""
    source: str = ""
    acquisition: Acquisition = Acquisition.SIGNAL
    observed_at_ms: int | None = None
    clock_domain: str = "host-utc"
    sequence: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "name_kind": self.name_kind.value,
            "quality": self.quality.value,
            "source": self.source,
            "acquisition": self.acquisition.value,
            "received_at_ms": self.received_at_ms,
            "receivedAt": format_rfc3339_ms(self.received_at_ms),
            "clock_domain": self.clock_domain,
            "sequence": self.sequence,
        }
        if self.unit:
            payload["unit"] = self.unit
        if self.value is not None:
            payload["value"] = self.value
        if self.observed_at_ms is not None:
            payload["observed_at_ms"] = self.observed_at_ms
            payload["observedAt"] = format_rfc3339_ms(self.observed_at_ms)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Observation:
        if "received_at_ms" in raw:
            received_ms = int(raw["received_at_ms"])
        elif "receivedAt" in raw:
            received_ms = parse_rfc3339_ms(raw["receivedAt"])
        else:
            raise TelemetryError("observation requires received_at_ms or receivedAt")

        observed_ms: int | None = None
        if raw.get("observed_at_ms") is not None:
            observed_ms = int(raw["observed_at_ms"])
        elif raw.get("observedAt") is not None:
            observed_ms = parse_rfc3339_ms(raw["observedAt"])

        return cls(
            name=str(raw["name"]),
            received_at_ms=received_ms,
            value=raw.get("value"),
            quality=Quality(raw.get("quality", Quality.VALID.value)),
            name_kind=NameKind(raw.get("name_kind", NameKind.PROPERTY.value)),
            unit=str(raw.get("unit", "")),
            source=str(raw.get("source", "")),
            acquisition=Acquisition(raw.get("acquisition", Acquisition.SIGNAL.value)),
            observed_at_ms=observed_ms,
            clock_domain=str(raw.get("clock_domain", "host-utc")),
            sequence=int(raw.get("sequence", 0)),
        )


def format_rfc3339_ms(epoch_ms: int) -> str:
    sec, ms = divmod(epoch_ms, 1000)
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms:03d}Z"


def parse_rfc3339_ms(value: str) -> int:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return round(dt.timestamp() * 1000)


def _enc_u32(buf: bytearray, value: int) -> None:
    buf.extend(struct.pack(">I", value))


def _enc_str(buf: bytearray, value: str) -> None:
    encoded = value.encode("utf-8")
    buf.extend(struct.pack(">I", len(encoded)))
    buf.extend(encoded)


def _enc_f64(buf: bytearray, value: float) -> None:
    normalized = 0.0 if value == 0.0 else float(value)
    buf.extend(struct.pack(">d", normalized))


def compute_fingerprint(
    vehicle_id: str,
    signals: Sequence[SignalSpec],
    profile_id: str = "",
    profile_version: str = "",
    vss_release: str = "6.1",
) -> bytes:
    """Compute SHA-256 over the cross-language VTD1 binary canonical dictionary layout."""
    buf = bytearray(FINGERPRINT_VERSION)
    _enc_str(buf, vehicle_id)
    _enc_str(buf, profile_id)
    _enc_str(buf, profile_version)
    _enc_str(buf, vss_release)
    sorted_signals = sorted(signals, key=lambda item: item.id)
    _enc_u32(buf, len(sorted_signals))
    for s in sorted_signals:
        _enc_u32(buf, s.id)
        _enc_str(buf, s.name)
        buf.append(_NAME_KIND_TO_PB[s.name_kind])
        _enc_str(buf, s.unit)
        buf.append(_VALUE_KIND_TO_PB[s.value_kind])
        _enc_str(buf, s.source)
        buf.append(_ACQUISITION_TO_PB[s.acquisition])
        _enc_str(buf, s.clock_domain)
        _enc_u32(buf, s.max_age_ms)
        if s.quantization is not None:
            buf.append(1)
            buf.extend(
                struct.pack(
                    ">qqi",
                    s.quantization.origin,
                    s.quantization.scale,
                    s.quantization.exponent,
                )
            )
        else:
            buf.append(0)
        if s.constraints is not None:
            c = s.constraints
            flags = (
                (1 if c.min is not None else 0)
                | (2 if c.max is not None else 0)
                | (4 if c.step is not None else 0)
            )
            buf.append(flags)
            if c.min is not None:
                _enc_f64(buf, c.min)
            if c.max is not None:
                _enc_f64(buf, c.max)
            if c.step is not None:
                _enc_f64(buf, c.step)
        else:
            buf.append(0)
    return hashlib.sha256(buf).digest()


def _datatype_to_value_kind(datatype: str) -> ValueKind:
    if datatype == "boolean":
        return ValueKind.BOOL
    if datatype == "string":
        return ValueKind.STRING
    if datatype.startswith("uint"):
        return ValueKind.UINT
    if datatype.startswith("int"):
        return ValueKind.INT
    if datatype in ("float", "double"):
        return ValueKind.FLOAT
    raise TelemetryError(f"unsupported scalar datatype for telemetry: {datatype!r}")


_HOST_GNSS_SPECS: tuple[
    tuple[str, ValueKind, str, Quantization | None, Constraints | None], ...
] = (
    (
        "Vehicle.CurrentLocation.Latitude",
        ValueKind.FLOAT,
        "degrees",
        Quantization(0, 1, -7),
        Constraints(min=-90.0, max=90.0),
    ),
    (
        "Vehicle.CurrentLocation.Longitude",
        ValueKind.FLOAT,
        "degrees",
        Quantization(0, 1, -7),
        Constraints(min=-180.0, max=180.0),
    ),
    (
        "Vehicle.CurrentLocation.Altitude",
        ValueKind.FLOAT,
        "m",
        Quantization(0, 1, -3),
        None,
    ),
    (
        "Vehicle.CurrentLocation.Heading",
        ValueKind.FLOAT,
        "degrees",
        Quantization(0, 1, -2),
        Constraints(min=0.0, max=360.0),
    ),
    (
        "Vehicle.CurrentLocation.HorizontalAccuracy",
        ValueKind.FLOAT,
        "m",
        Quantization(0, 1, -3),
        Constraints(min=0.0),
    ),
    (
        "Vehicle.CurrentLocation.VerticalAccuracy",
        ValueKind.FLOAT,
        "m",
        Quantization(0, 1, -3),
        Constraints(min=0.0),
    ),
    (
        "Vehicle.CurrentLocation.GNSSReceiver.FixType",
        ValueKind.STRING,
        "",
        None,
        None,
    ),
)

_HOST_IMU_SPECS: tuple[tuple[str, ValueKind, str, Quantization | None, Constraints | None], ...] = (
    (
        "Vehicle.Acceleration.Longitudinal",
        ValueKind.FLOAT,
        "m/s^2",
        Quantization(0, 1, -3),
        None,
    ),
    (
        "Vehicle.Acceleration.Lateral",
        ValueKind.FLOAT,
        "m/s^2",
        Quantization(0, 1, -3),
        None,
    ),
    (
        "Vehicle.Acceleration.Vertical",
        ValueKind.FLOAT,
        "m/s^2",
        Quantization(0, 1, -3),
        None,
    ),
    (
        "Vehicle.AngularVelocity.Roll",
        ValueKind.FLOAT,
        "degrees/s",
        Quantization(0, 1, -2),
        None,
    ),
    (
        "Vehicle.AngularVelocity.Pitch",
        ValueKind.FLOAT,
        "degrees/s",
        Quantization(0, 1, -2),
        None,
    ),
    (
        "Vehicle.AngularVelocity.Yaw",
        ValueKind.FLOAT,
        "degrees/s",
        Quantization(0, 1, -2),
        None,
    ),
    (
        "Vehicle.Orientation.Roll",
        ValueKind.FLOAT,
        "degrees",
        Quantization(0, 1, -2),
        None,
    ),
    (
        "Vehicle.Orientation.Pitch",
        ValueKind.FLOAT,
        "degrees",
        Quantization(0, 1, -2),
        None,
    ),
    (
        "Vehicle.Orientation.Yaw",
        ValueKind.FLOAT,
        "degrees",
        Quantization(0, 1, -2),
        None,
    ),
)

_HOST_DEFAULT_QUANTIZATION: dict[str, Quantization] = {
    name: quant for name, _, _, quant, _ in (*_HOST_GNSS_SPECS, *_HOST_IMU_SPECS) if quant
}
_HOST_DEFAULT_QUANTIZATION["Vehicle.Speed"] = Quantization(0, 1, -2)


def host_gnss_signals(
    *,
    source: str = "host.gnss",
    clock_domain: str = "gnss-utc",
    include_speed: bool = False,
    start_id: int = 1,
) -> list[SignalSpec]:
    specs: list[SignalSpec] = []
    next_id = start_id
    for name, vkind, unit, quant, constraints in _HOST_GNSS_SPECS:
        specs.append(
            SignalSpec(
                id=next_id,
                name=name,
                name_kind=NameKind.PROPERTY,
                unit=unit,
                value_kind=vkind,
                source=source,
                acquisition=Acquisition.HOST,
                clock_domain=clock_domain,
                quantization=quant,
                constraints=constraints,
            )
        )
        next_id += 1
    if include_speed:
        specs.append(
            SignalSpec(
                id=next_id,
                name="Vehicle.Speed",
                name_kind=NameKind.PROPERTY,
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source=source,
                acquisition=Acquisition.HOST,
                clock_domain=clock_domain,
                quantization=Quantization(0, 1, -2),
                constraints=Constraints(min=0.0),
            )
        )
    return specs


def host_imu_signals(
    *,
    source: str = "host.imu",
    clock_domain: str = "host-utc",
    start_id: int = 1,
) -> list[SignalSpec]:
    specs: list[SignalSpec] = []
    next_id = start_id
    for name, vkind, unit, quant, constraints in _HOST_IMU_SPECS:
        specs.append(
            SignalSpec(
                id=next_id,
                name=name,
                name_kind=NameKind.PROPERTY,
                unit=unit,
                value_kind=vkind,
                source=source,
                acquisition=Acquisition.HOST,
                clock_domain=clock_domain,
                quantization=quant,
                constraints=constraints,
            )
        )
        next_id += 1
    return specs


def host_sensor_signals(
    *,
    gnss_source: str = "host.gnss",
    imu_source: str = "host.imu",
    include_gnss_speed: bool = False,
    start_id: int = 1,
) -> list[SignalSpec]:
    gnss = host_gnss_signals(
        source=gnss_source, include_speed=include_gnss_speed, start_id=start_id
    )
    imu = host_imu_signals(source=imu_source, start_id=start_id + len(gnss))
    return [*gnss, *imu]


def _signal_source_label(binding: dict[str, Any]) -> str:
    if "dbc" in binding:
        return f"dbc:{binding['dbc']}:{binding['message']}.{binding['signal']}"
    if "source" in binding:
        return f"source:{binding['source']}.{binding['output']}"
    channel = binding.get("channel", "can0")
    return f"{channel}:{binding['id']}"


def _query_source_label(binding: dict[str, Any]) -> str:
    if "source" in binding:
        return f"source:{binding['source']}.{binding['output']}"
    return f"query:{binding['endpoint']}"


def _read_decode(read: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("signal", "query"):
        binding = read.get(key)
        if isinstance(binding, dict) and isinstance(binding.get("decode"), dict):
            return binding["decode"]
    return None


def _type_quantization(
    value_kind: ValueKind,
    read: dict[str, Any],
    *,
    step: float | None,
    origin: float | int | None,
) -> Quantization | None:
    """Assign a quantization grid from an explicit step, else from the value type.

    Integer types use a unit grid. Float values decoded from a scaled integer
    CAN/query field use that field's offset and |scale|.
    """
    if step is not None:
        return Quantization.from_decimal(origin or 0, step)
    if value_kind in (ValueKind.INT, ValueKind.UINT):
        return Quantization.from_decimal(origin or 0, 1)
    if value_kind != ValueKind.FLOAT:
        return None
    decode = _read_decode(read)
    if decode is None:
        return None
    decode_type = decode.get("type")
    if decode_type not in (None, "int", "uint"):
        return None
    scale = decode.get("scale", 1)
    offset = decode.get("offset", 0)
    try:
        magnitude = abs(scale if isinstance(scale, Decimal) else Decimal(str(scale)))
        return Quantization.from_decimal(offset, magnitude)
    except (InvalidOperation, TelemetryError, TypeError, ValueError):
        return None


def build_dictionary(
    vehicle_id: str,
    *,
    document: dict[str, Any] | None = None,
    extra_signals: Sequence[SignalSpec] = (),
    include_host_sensors: bool = False,
    include_gnss_speed: bool = False,
    clock_domain: str = "host-utc",
) -> Dictionary:
    """Build a canonical Dictionary from a resolved vehicle profile and optional host signals."""
    vss_release = (document or {}).get("vss", "6.1")
    catalog = load_catalog(vss_release)
    signals: list[SignalSpec] = []
    next_id = 1

    if document is not None:
        for path, prop in sorted(document.get("properties", {}).items()):
            entry = catalog.get(path)
            if entry is None:
                continue
            dtype = entry.get("datatype", "")
            if dtype.endswith("[]"):
                continue
            vkind = _datatype_to_value_kind(dtype)
            # Text stays available for live snapshots. Trip dictionaries store bools and numbers.
            if vkind == ValueKind.STRING:
                continue
            unit = entry.get("unit", "")
            limits = numeric_limits(entry)

            read = prop.get("read")
            if read:
                read_constraints = read.get("constraints") or {}
                merged_min = read_constraints.get("min", limits.get("min"))
                merged_max = read_constraints.get("max", limits.get("max"))
                step = read_constraints.get("step")
                constraints = (
                    Constraints(min=merged_min, max=merged_max, step=step)
                    if (merged_min is not None or merged_max is not None or step is not None)
                    else None
                )
                quant = _type_quantization(vkind, read, step=step, origin=merged_min)
                max_age_ms = int((read.get("policy") or {}).get("max_age_ms") or 0)

                if "signal" in read:
                    signals.append(
                        SignalSpec(
                            id=next_id,
                            name=path,
                            name_kind=NameKind.PROPERTY,
                            unit=unit,
                            value_kind=vkind,
                            source=_signal_source_label(read["signal"]),
                            acquisition=Acquisition.SIGNAL,
                            clock_domain=clock_domain,
                            quantization=quant,
                            constraints=constraints,
                            max_age_ms=max_age_ms,
                        )
                    )
                    next_id += 1
                if "query" in read:
                    signals.append(
                        SignalSpec(
                            id=next_id,
                            name=path,
                            name_kind=NameKind.PROPERTY,
                            unit=unit,
                            value_kind=vkind,
                            source=_query_source_label(read["query"]),
                            acquisition=Acquisition.QUERY,
                            clock_domain=clock_domain,
                            quantization=quant,
                            constraints=constraints,
                            max_age_ms=max_age_ms,
                        )
                    )
                    next_id += 1
            elif "value" in prop:
                signals.append(
                    SignalSpec(
                        id=next_id,
                        name=path,
                        name_kind=NameKind.PROPERTY,
                        unit=unit,
                        value_kind=vkind,
                        source="static",
                        acquisition=Acquisition.STATIC,
                        clock_domain=clock_domain,
                    )
                )
                next_id += 1

        for qname, query in sorted(document.get("queries", {}).items()):
            endpoint = query.get("endpoint", "")
            if "outputs" in query:
                for out_name, out_spec in sorted(query["outputs"].items()):
                    dtype = out_spec.get("datatype", "")
                    if dtype.endswith("[]") or dtype == "string":
                        continue
                    signals.append(
                        SignalSpec(
                            id=next_id,
                            name=f"{qname}.{out_name}",
                            name_kind=NameKind.QUERY,
                            unit=out_spec.get("unit", ""),
                            value_kind=_datatype_to_value_kind(dtype),
                            source=f"query:{endpoint}",
                            acquisition=Acquisition.QUERY,
                            clock_domain=clock_domain,
                        )
                    )
                    next_id += 1
            elif (
                "datatype" in query
                and not query["datatype"].endswith("[]")
                and query["datatype"] != "string"
            ):
                signals.append(
                    SignalSpec(
                        id=next_id,
                        name=qname,
                        name_kind=NameKind.QUERY,
                        unit=query.get("unit", ""),
                        value_kind=_datatype_to_value_kind(query["datatype"]),
                        source=f"query:{endpoint}",
                        acquisition=Acquisition.QUERY,
                        clock_domain=clock_domain,
                    )
                )
                next_id += 1

    existing_keys = {(s.name, s.source) for s in signals}
    appended: list[SignalSpec] = []
    if include_host_sensors:
        appended.extend(host_sensor_signals(include_gnss_speed=include_gnss_speed))
    appended.extend(extra_signals)

    for spec in appended:
        key = (spec.name, spec.source)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        signals.append(
            SignalSpec(
                id=next_id,
                name=spec.name,
                name_kind=spec.name_kind,
                unit=spec.unit,
                value_kind=spec.value_kind,
                source=spec.source,
                acquisition=spec.acquisition,
                clock_domain=spec.clock_domain,
                quantization=spec.quantization,
                constraints=spec.constraints,
                max_age_ms=spec.max_age_ms,
            )
        )
        next_id += 1

    return Dictionary(
        vehicle_id=vehicle_id,
        signals=tuple(signals),
        profile_id=str((document or {}).get("id", "")),
        profile_version=str((document or {}).get("version", "")),
        vss_release=vss_release,
    )


def infer_dictionary(
    vehicle_id: str,
    observations: Sequence[Observation],
    *,
    vss_release: str = "6.1",
) -> Dictionary:
    """Infer a Dictionary directly from observations when no vehicle profile is supplied."""
    catalog = load_catalog(vss_release)
    seen: dict[tuple[str, str], SignalSpec] = {}
    next_id = 1
    for obs in observations:
        key = (obs.name, obs.source)
        if key in seen:
            continue
        entry = catalog.get(obs.name)
        unit = obs.unit or (entry.get("unit", "") if entry else "")
        constraints: Constraints | None = None
        if entry is not None and not entry.get("datatype", "").endswith("[]"):
            vkind = _datatype_to_value_kind(entry["datatype"])
            limits = numeric_limits(entry)
            if limits:
                constraints = Constraints(min=limits.get("min"), max=limits.get("max"))
        else:
            vkind = _infer_value_kind(obs.value)
        if vkind in (ValueKind.INT, ValueKind.UINT):
            quant = Quantization.from_decimal(
                constraints.min if constraints is not None and constraints.min is not None else 0,
                1,
            )
        elif vkind == ValueKind.FLOAT:
            quant = _HOST_DEFAULT_QUANTIZATION.get(obs.name)
        else:
            quant = None
        seen[key] = SignalSpec(
            id=next_id,
            name=obs.name,
            name_kind=obs.name_kind,
            unit=unit,
            value_kind=vkind,
            source=obs.source,
            acquisition=obs.acquisition,
            clock_domain=obs.clock_domain,
            quantization=quant,
            constraints=constraints,
        )
        next_id += 1
    return Dictionary(
        vehicle_id=vehicle_id,
        signals=tuple(seen.values()),
        vss_release=vss_release,
    )


def _infer_value_kind(value: Any) -> ValueKind:
    if isinstance(value, bool):
        return ValueKind.BOOL
    if isinstance(value, int):
        return ValueKind.INT
    if isinstance(value, str):
        return ValueKind.STRING
    return ValueKind.FLOAT


def _check_str_limit(label: str, value: str, limits: StreamLimits) -> None:
    if len(value.encode("utf-8")) > limits.max_string_bytes:
        raise TelemetryError(f"{label} exceeds max string length ({limits.max_string_bytes} bytes)")


def _validate_dictionary_limits(dictionary: Dictionary, limits: StreamLimits) -> None:
    if len(dictionary.signals) > limits.max_signals:
        raise TelemetryError(
            f"dictionary signal count {len(dictionary.signals)} exceeds limit {limits.max_signals}"
        )
    _check_str_limit("vehicle_id", dictionary.vehicle_id, limits)
    _check_str_limit("profile_id", dictionary.profile_id, limits)
    _check_str_limit("profile_version", dictionary.profile_version, limits)
    _check_str_limit("vss_release", dictionary.vss_release, limits)
    for spec in dictionary.signals:
        _check_str_limit(f"signal[{spec.id}].name", spec.name, limits)
        _check_str_limit(f"signal[{spec.id}].unit", spec.unit, limits)
        _check_str_limit(f"signal[{spec.id}].source", spec.source, limits)
        _check_str_limit(f"signal[{spec.id}].clock_domain", spec.clock_domain, limits)


def dictionary_to_pb(
    dictionary: Dictionary,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> telemetry_pb2.Dictionary:
    _validate_dictionary_limits(dictionary, limits)
    pb = telemetry_pb2.Dictionary(
        fingerprint=dictionary.fingerprint,
        vehicle_id=dictionary.vehicle_id,
        profile_id=dictionary.profile_id,
        profile_version=dictionary.profile_version,
        vss_release=dictionary.vss_release,
    )
    for spec in dictionary.signals:
        sig_pb = pb.signals.add(
            id=spec.id,
            name=spec.name,
            name_kind=_NAME_KIND_TO_PB[spec.name_kind],
            unit=spec.unit,
            value_kind=_VALUE_KIND_TO_PB[spec.value_kind],
            source=spec.source,
            acquisition=_ACQUISITION_TO_PB[spec.acquisition],
            clock_domain=spec.clock_domain,
            max_age_ms=spec.max_age_ms,
        )
        if spec.quantization is not None:
            sig_pb.quantization.origin = spec.quantization.origin
            sig_pb.quantization.scale = spec.quantization.scale
            sig_pb.quantization.exponent = spec.quantization.exponent
        if spec.constraints is not None:
            if spec.constraints.min is not None:
                sig_pb.constraints.min = spec.constraints.min
            if spec.constraints.max is not None:
                sig_pb.constraints.max = spec.constraints.max
            if spec.constraints.step is not None:
                sig_pb.constraints.step = spec.constraints.step
    return pb


def dictionary_from_pb(
    pb: telemetry_pb2.Dictionary,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> Dictionary:
    if len(pb.signals) > limits.max_signals:
        raise TelemetryError(
            f"dictionary signal count {len(pb.signals)} exceeds limit {limits.max_signals}"
        )
    signals: list[SignalSpec] = []
    for sig_pb in pb.signals:
        name_kind = _PB_TO_NAME_KIND.get(sig_pb.name_kind)
        if name_kind is None:
            raise TelemetryError(f"unsupported NameKind enum value: {sig_pb.name_kind}")
        value_kind = _PB_TO_VALUE_KIND.get(sig_pb.value_kind)
        if value_kind is None:
            raise TelemetryError(f"unsupported ValueKind enum value: {sig_pb.value_kind}")
        acquisition = _PB_TO_ACQUISITION.get(sig_pb.acquisition)
        if acquisition is None:
            raise TelemetryError(f"unsupported Acquisition enum value: {sig_pb.acquisition}")
        quant: Quantization | None = None
        if sig_pb.HasField("quantization"):
            quant = Quantization(
                origin=int(sig_pb.quantization.origin),
                scale=int(sig_pb.quantization.scale),
                exponent=int(sig_pb.quantization.exponent),
            )
        constraints: Constraints | None = None
        if sig_pb.HasField("constraints"):
            c_pb = sig_pb.constraints
            constraints = Constraints(
                min=c_pb.min if c_pb.HasField("min") else None,
                max=c_pb.max if c_pb.HasField("max") else None,
                step=c_pb.step if c_pb.HasField("step") else None,
            )
        signals.append(
            SignalSpec(
                id=sig_pb.id,
                name=sig_pb.name,
                name_kind=name_kind,
                unit=sig_pb.unit,
                value_kind=value_kind,
                source=sig_pb.source,
                acquisition=acquisition,
                clock_domain=sig_pb.clock_domain,
                quantization=quant,
                constraints=constraints,
                max_age_ms=sig_pb.max_age_ms,
            )
        )
    dictionary = Dictionary(
        vehicle_id=pb.vehicle_id,
        signals=tuple(signals),
        profile_id=pb.profile_id,
        profile_version=pb.profile_version,
        vss_release=pb.vss_release or "6.1",
        fingerprint=bytes(pb.fingerprint),
    )
    _validate_dictionary_limits(dictionary, limits)
    return dictionary


def _pack_bitset(bits: Sequence[bool]) -> bytes:
    buf = bytearray((len(bits) + 7) // 8)
    for idx, flag in enumerate(bits):
        if flag:
            buf[idx >> 3] |= 1 << (idx & 7)
    return bytes(buf)


def _unpack_bitset(data: bytes, count: int) -> list[bool]:
    expected_bytes = (count + 7) // 8
    if len(data) != expected_bytes:
        raise TelemetryError(
            f"bitset length mismatch: expected {expected_bytes} bytes for {count} samples, got {len(data)}"
        )
    rem = count & 7
    if rem and data and (data[-1] & ~((1 << rem) - 1)):
        raise TelemetryError("bitset has non-zero trailing padding bits")
    return [bool((data[idx >> 3] >> (idx & 7)) & 1) for idx in range(count)]


def _validate_and_prepare_value(
    obs: Observation,
    spec: SignalSpec,
    *,
    downgrade_invalid: bool,
    limits: StreamLimits = FILE_LIMITS,
) -> tuple[Quality, bool | int | float | str | None]:
    if obs.quality in (Quality.INVALID, Quality.UNAVAILABLE):
        return obs.quality, None

    val = obs.value
    if val is None:
        if obs.quality == Quality.STALE:
            return Quality.STALE, None
        if downgrade_invalid:
            return Quality.INVALID, None
        raise TelemetryError(f"{spec.name}: VALID observation requires a value")

    try:
        if spec.value_kind == ValueKind.BOOL:
            if type(val) is not bool:
                raise TelemetryError(f"{spec.name}: expected boolean, got {type(val).__name__}")
            return obs.quality, val
        if spec.value_kind == ValueKind.STRING:
            if not isinstance(val, str):
                raise TelemetryError(f"{spec.name}: expected string, got {type(val).__name__}")
            _check_str_limit(f"{spec.name} value", val, limits)
            return obs.quality, val
        if type(val) is bool or not isinstance(val, (int, float)):
            raise TelemetryError(f"{spec.name}: expected numeric value, got {type(val).__name__}")
        if not math.isfinite(float(val)):
            raise TelemetryError(f"{spec.name}: value must be finite")
        if spec.value_kind in (ValueKind.INT, ValueKind.UINT):
            if isinstance(val, float) and not val.is_integer():
                raise TelemetryError(f"{spec.name}: expected integer value, got {val}")
            ival = int(val)
            if spec.value_kind == ValueKind.UINT and ival < 0:
                raise TelemetryError(f"{spec.name}: unsigned integer cannot be negative")
            if spec.quantization is not None:
                snapped = _dequantize_step(_quantize_step(ival, spec), spec)
                if type(snapped) is not int:
                    raise TelemetryError(f"{spec.name}: quantized integer value must be integral")
                ival = snapped
                _check_numeric_range(ival, spec)
            elif spec.constraints is not None:
                check_constraints(ival, spec.constraints.as_dict())
            return obs.quality, ival
        # FLOAT
        fval = float(val)
        if spec.quantization is not None:
            step = _quantize_step(fval, spec)
            quantized = _snapped_decimal(step, spec)
            _check_numeric_range(quantized, spec)
            fval = float(quantized)
        elif spec.constraints is not None:
            check_constraints(fval, spec.constraints.as_dict())
        return obs.quality, fval
    except ValueError as exc:
        if downgrade_invalid:
            return Quality.INVALID, None
        if isinstance(exc, TelemetryError):
            raise
        raise TelemetryError(f"{spec.name}: {exc}") from exc


def _check_numeric_range(value: int | float | Decimal, spec: SignalSpec) -> None:
    """Reject a value outside min/max. Step alignment is handled by quantization snap."""
    constraints = spec.constraints
    if constraints is None:
        return
    bounds: dict[str, float] = {}
    if constraints.min is not None:
        bounds["min"] = constraints.min
    if constraints.max is not None:
        bounds["max"] = constraints.max
    if bounds:
        check_constraints(value, bounds)


def _quantize_step(value: int | float | Decimal, spec: SignalSpec) -> int:
    """Return the nearest quantization step, rounding ties half away from zero."""
    if spec.quantization is None:
        step = int(value)
        if not (_MIN_SINT64 <= step <= _MAX_SINT64):
            raise TelemetryError(f"{spec.name}: integer value {step} out of sint64 range")
        return step
    q = spec.quantization
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if not dec.is_finite():
        raise TelemetryError(f"{spec.name}: value must be finite")
    scaled = dec * (Decimal(10) ** (-q.exponent))
    quotient = (scaled - Decimal(q.origin)) / Decimal(q.scale)
    step = int(quotient.to_integral_value(rounding=ROUND_HALF_UP))
    if not (_MIN_SINT64 <= step <= _MAX_SINT64):
        raise TelemetryError(f"{spec.name}: quantized step {step} out of sint64 range")
    return step


def _snapped_decimal(step: int, spec: SignalSpec) -> Decimal:
    q = spec.quantization
    if q is None:
        return Decimal(step)
    return Decimal(q.origin + step * q.scale) * (Decimal(10) ** q.exponent)


def _dequantize_step(step: int, spec: SignalSpec) -> int | float:
    if spec.quantization is None:
        return int(step)
    dec = _snapped_decimal(step, spec)
    if spec.value_kind in (ValueKind.INT, ValueKind.UINT) and dec == dec.to_integral_value():
        return int(dec)
    return float(dec)


def _canonical_eq_key(
    quality: Quality,
    value: bool | int | float | str | None,
    spec: SignalSpec,
) -> Any:
    if value is None:
        return (quality, None)
    if spec.value_kind in (ValueKind.INT, ValueKind.UINT) or (
        spec.value_kind == ValueKind.FLOAT and spec.quantization is not None
    ):
        assert isinstance(value, (int, float)) and not isinstance(value, bool)
        return (quality, _quantize_step(value, spec))
    return (quality, value)


def _check_sint64(value: int, label: str) -> int:
    if not (_MIN_SINT64 <= value <= _MAX_SINT64):
        raise TelemetryError(f"{label} out of sint64 range")
    return value


def _validate_run_lengths(run_lengths: Sequence[int], expected: int, label: str) -> None:
    total = 0
    for count in run_lengths:
        c = int(count)
        if c <= 0:
            raise TelemetryError(f"{label} run length must be positive")
        total += c
        if total > expected:
            raise TelemetryError(f"{label} RLE length mismatch")
    if total != expected:
        raise TelemetryError(f"{label} RLE length mismatch")


def _encode_quantized_deltas(steps: Sequence[int]) -> telemetry_pb2.QuantizedDeltas:
    raw_pb = telemetry_pb2.QuantizedDeltas(first_step=_check_sint64(steps[0], "first_step"))
    if len(steps) > 1:
        raw_pb.step_deltas.extend(
            _check_sint64(steps[i] - steps[i - 1], "step_delta") for i in range(1, len(steps))
        )

    run_vals: list[int] = [steps[0]]
    run_lens: list[int] = [1]
    for step in steps[1:]:
        if step == run_vals[-1]:
            run_lens[-1] += 1
        else:
            run_vals.append(step)
            run_lens.append(1)

    if len(run_vals) == len(steps):
        return raw_pb

    rle_pb = telemetry_pb2.QuantizedDeltas(first_step=_check_sint64(run_vals[0], "first_step"))
    if len(run_vals) > 1:
        rle_pb.step_deltas.extend(
            _check_sint64(run_vals[i] - run_vals[i - 1], "step_delta")
            for i in range(1, len(run_vals))
        )
    rle_pb.run_lengths.extend(run_lens)
    return rle_pb if rle_pb.ByteSize() < raw_pb.ByteSize() else raw_pb


def _decode_quantized_deltas(pb: telemetry_pb2.QuantizedDeltas, expected: int) -> list[int]:
    if expected == 0:
        return []
    values = [int(pb.first_step)]
    for delta in pb.step_deltas:
        nxt = values[-1] + int(delta)
        _check_sint64(nxt, "quantized step")
        values.append(nxt)
    if not pb.run_lengths:
        if len(values) != expected:
            raise TelemetryError("quantized delta count mismatch")
        return values
    if len(pb.run_lengths) != len(values):
        raise TelemetryError("quantized run_lengths count mismatch")
    _validate_run_lengths(pb.run_lengths, expected, "quantized")
    expanded: list[int] = []
    for val, count in zip(values, pb.run_lengths, strict=True):
        expanded.extend([val] * int(count))
    return expanded


def _encode_raw_doubles(values: Sequence[float]) -> telemetry_pb2.RawDoubles:
    raw_pb = telemetry_pb2.RawDoubles(values=values)
    run_vals: list[float] = [values[0]]
    run_lens: list[int] = [1]
    for val in values[1:]:
        if val == run_vals[-1]:
            run_lens[-1] += 1
        else:
            run_vals.append(val)
            run_lens.append(1)
    if len(run_vals) == len(values):
        return raw_pb
    rle_pb = telemetry_pb2.RawDoubles(values=run_vals, run_lengths=run_lens)
    return rle_pb if rle_pb.ByteSize() < raw_pb.ByteSize() else raw_pb


def _decode_raw_doubles(pb: telemetry_pb2.RawDoubles, expected: int) -> list[float]:
    for val in pb.values:
        if not math.isfinite(float(val)):
            raise TelemetryError("raw double value must be finite")
    if not pb.run_lengths:
        if len(pb.values) != expected:
            raise TelemetryError("raw double count mismatch")
        return [float(v) for v in pb.values]
    if len(pb.run_lengths) != len(pb.values):
        raise TelemetryError("raw double run_lengths mismatch")
    _validate_run_lengths(pb.run_lengths, expected, "raw double")
    expanded: list[float] = []
    for val, count in zip(pb.values, pb.run_lengths, strict=True):
        expanded.extend([float(val)] * int(count))
    return expanded


def _encode_bool_runs(values: Sequence[bool]) -> telemetry_pb2.BoolRuns:
    initial = bool(values[0])
    runs: list[int] = [1]
    current = initial
    for val in values[1:]:
        bval = bool(val)
        if bval == current:
            runs[-1] += 1
        else:
            current = bval
            runs.append(1)
    return telemetry_pb2.BoolRuns(initial_value=initial, run_lengths=runs)


def _decode_bool_runs(pb: telemetry_pb2.BoolRuns, expected: int) -> list[bool]:
    _validate_run_lengths(pb.run_lengths, expected, "bool")
    expanded: list[bool] = []
    current = bool(pb.initial_value)
    for count in pb.run_lengths:
        expanded.extend([current] * int(count))
        current = not current
    return expanded


def _encode_string_runs(values: Sequence[str]) -> telemetry_pb2.StringRuns:
    run_vals: list[str] = [values[0]]
    run_lens: list[int] = [1]
    for val in values[1:]:
        if val == run_vals[-1]:
            run_lens[-1] += 1
        else:
            run_vals.append(val)
            run_lens.append(1)
    if len(run_vals) == len(values):
        return telemetry_pb2.StringRuns(values=values)
    return telemetry_pb2.StringRuns(values=run_vals, run_lengths=run_lens)


def _decode_string_runs(
    pb: telemetry_pb2.StringRuns,
    expected: int,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> list[str]:
    for val in pb.values:
        _check_str_limit("string value", str(val), limits)
    if not pb.run_lengths:
        if len(pb.values) != expected:
            raise TelemetryError("string count mismatch")
        return [str(v) for v in pb.values]
    if len(pb.run_lengths) != len(pb.values):
        raise TelemetryError("string run_lengths mismatch")
    _validate_run_lengths(pb.run_lengths, expected, "string")
    expanded: list[str] = []
    for val, count in zip(pb.values, pb.run_lengths, strict=True):
        expanded.extend([str(val)] * int(count))
    return expanded


def encode_batch(
    dictionary: Dictionary,
    observations: Sequence[Observation],
    *,
    downgrade_invalid: bool = False,
    emit_on_change: bool = False,
    limits: StreamLimits = FILE_LIMITS,
) -> telemetry_pb2.Batch:
    """Encode observations into a columnar compressed protobuf Batch."""
    _validate_dictionary_limits(dictionary, limits)
    if not observations:
        return telemetry_pb2.Batch(
            dictionary_fingerprint=dictionary.fingerprint,
            base_received_ms=0,
        )

    grouped: dict[int, list[tuple[Observation, Quality, bool | int | float | str | None]]] = {}
    for obs in observations:
        spec = dictionary.resolve_signal(obs.name, obs.source)
        quality, value = _validate_and_prepare_value(
            obs,
            spec,
            downgrade_invalid=downgrade_invalid,
            limits=limits,
        )
        grouped.setdefault(spec.id, []).append((obs, quality, value))

    if emit_on_change:
        filtered_grouped: dict[
            int, list[tuple[Observation, Quality, bool | int | float | str | None]]
        ] = {}
        for signal_id, entries in grouped.items():
            spec = dictionary.by_id(signal_id)
            kept: list[tuple[Observation, Quality, bool | int | float | str | None]] = []
            last_key: Any = object()
            last_emitted_ms = 0
            for item in entries:
                obs, quality, value = item
                key = _canonical_eq_key(quality, value, spec)
                heartbeat_due = (
                    spec.max_age_ms > 0
                    and (obs.received_at_ms - last_emitted_ms) >= spec.max_age_ms
                )
                if not kept or key != last_key or heartbeat_due:
                    kept.append(item)
                    last_key = key
                    last_emitted_ms = obs.received_at_ms
            filtered_grouped[signal_id] = kept
        grouped = filtered_grouped

    base_received_ms = min(
        obs.received_at_ms for entries in grouped.values() for obs, _, _ in entries
    )
    batch = telemetry_pb2.Batch(
        dictionary_fingerprint=dictionary.fingerprint,
        base_received_ms=base_received_ms,
    )

    for signal_id in sorted(grouped):
        spec = dictionary.by_id(signal_id)
        entries = grouped[signal_id]
        count = len(entries)
        if count > limits.max_samples_per_series:
            raise TelemetryError(
                f"{spec.name}: sample count {count} exceeds limit {limits.max_samples_per_series}"
            )
        ts = [obs.received_at_ms for obs, _, _ in entries]
        for idx in range(1, count):
            if ts[idx] < ts[idx - 1]:
                raise TelemetryError(f"{spec.name}: receipt timestamps must be non-decreasing")
        seqs = [obs.sequence for obs, _, _ in entries]
        if any(s < 0 for s in seqs):
            raise TelemetryError(f"{spec.name}: sequence numbers must be non-negative")
        qualities = [q for _, q, _ in entries]

        series = batch.series.add(
            signal_id=signal_id,
            start_sequence=seqs[0],
            sample_count=count,
            first_received_delta_ms=ts[0] - base_received_ms,
        )

        # Delta-of-delta receipt timestamps.
        if count >= 2:
            prev_interval = ts[1] - ts[0]
            series.first_interval_ms = prev_interval
            for idx in range(2, count):
                interval = ts[idx] - ts[idx - 1]
                series.received_dod_ms.append(interval - prev_interval)
                prev_interval = interval

        # Optional measurement timestamps.
        present_obs = [obs.observed_at_ms is not None for obs, _, _ in entries]
        if any(present_obs):
            series.has_observed_at = True
            if not all(present_obs):
                series.observed_present_bits = _pack_bitset(present_obs)
            for obs, _, _ in entries:
                if obs.observed_at_ms is not None:
                    series.observed_offset_ms.append(obs.observed_at_ms - obs.received_at_ms)

        # Sequence deltas only when non-contiguous.
        if count >= 2:
            deltas = [seqs[i] - seqs[i - 1] for i in range(1, count)]
            if any(d < 0 for d in deltas):
                raise TelemetryError(f"{spec.name}: sequence numbers must be non-decreasing")
            if any(d > _MAX_UINT32 for d in deltas):
                raise TelemetryError(f"{spec.name}: sequence delta exceeds uint32 range")
            if any(d != 1 for d in deltas):
                series.sequence_deltas.extend(deltas)

        # Quality encoding.
        if all(q == qualities[0] for q in qualities):
            series.uniform_quality = _QUALITY_TO_PB[qualities[0]]
        else:
            q_vals = [_QUALITY_TO_PB[qualities[0]]]
            q_runs = [1]
            for q in qualities[1:]:
                pb_q = _QUALITY_TO_PB[q]
                if pb_q == q_vals[-1]:
                    q_runs[-1] += 1
                else:
                    q_vals.append(pb_q)
                    q_runs.append(1)
            series.quality_runs.values.extend(q_vals)
            series.quality_runs.run_lengths.extend(q_runs)

        # Presence bitset only when deviating from default (VALID/STALE carry values).
        actual_present = [val is not None for _, _, val in entries]
        default_present = [q in (Quality.VALID, Quality.STALE) for q in qualities]
        if actual_present != default_present:
            series.value_present_bits = _pack_bitset(actual_present)

        values = [val for _, _, val in entries if val is not None]
        if not values:
            continue

        if spec.value_kind == ValueKind.BOOL:
            series.bool_runs.CopyFrom(_encode_bool_runs([bool(v) for v in values]))
        elif spec.value_kind == ValueKind.STRING:
            series.string_runs.CopyFrom(_encode_string_runs([str(v) for v in values]))
        elif spec.value_kind in (ValueKind.INT, ValueKind.UINT):
            steps = [_quantize_step(int(v), spec) for v in values]
            series.quantized.CopyFrom(_encode_quantized_deltas(steps))
        elif spec.quantization is not None:
            steps = [_quantize_step(float(v), spec) for v in values]
            series.quantized.CopyFrom(_encode_quantized_deltas(steps))
        else:
            series.raw_doubles.CopyFrom(_encode_raw_doubles([float(v) for v in values]))

    return batch


def _validate_decoded_value(
    quality: Quality,
    val: bool | int | float | str | None,
    spec: SignalSpec,
) -> None:
    if quality in (Quality.INVALID, Quality.UNAVAILABLE):
        if val is not None:
            raise TelemetryError(f"{spec.name}: {quality.value} sample must not carry a value")
        return
    if val is None:
        if quality == Quality.VALID:
            raise TelemetryError(f"{spec.name}: VALID sample missing value")
        return
    if spec.value_kind in (ValueKind.INT, ValueKind.UINT):
        if type(val) is not int:
            raise TelemetryError(f"{spec.name}: expected integer value on decode")
        if spec.value_kind == ValueKind.UINT and val < 0:
            raise TelemetryError(f"{spec.name}: unsigned integer cannot be negative")
        if spec.constraints is not None:
            try:
                check_constraints(val, spec.constraints.as_dict())
            except ValueError as exc:
                raise TelemetryError(f"{spec.name}: {exc}") from exc
    elif spec.value_kind == ValueKind.FLOAT:
        if type(val) is bool or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise TelemetryError(f"{spec.name}: decoded float value must be finite")
        if spec.constraints is not None:
            try:
                check_constraints(val, spec.constraints.as_dict())
            except ValueError as exc:
                raise TelemetryError(f"{spec.name}: {exc}") from exc


def decode_batch(
    dictionary: Dictionary,
    batch: telemetry_pb2.Batch,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> list[Observation]:
    """Decode a protobuf Batch into Observation objects, verifying fingerprint and invariants."""
    _validate_dictionary_limits(dictionary, limits)
    if bytes(batch.dictionary_fingerprint) != dictionary.fingerprint:
        raise TelemetryError("batch dictionary fingerprint mismatch")
    if len(batch.series) > limits.max_signals:
        raise TelemetryError(
            f"batch series count {len(batch.series)} exceeds limit {limits.max_signals}"
        )

    observations: list[Observation] = []
    seen_signal_ids: set[int] = set()
    for series in batch.series:
        spec = dictionary.by_id(series.signal_id)
        if spec.id in seen_signal_ids:
            raise TelemetryError(f"duplicate signal_id {spec.id} in batch")
        seen_signal_ids.add(spec.id)
        count = int(series.sample_count)
        if count == 0:
            continue
        if count > limits.max_samples_per_series:
            raise TelemetryError(
                f"{spec.name}: sample count {count} exceeds limit {limits.max_samples_per_series}"
            )

        # Reconstruct receipt timestamps.
        if series.first_received_delta_ms < 0:
            raise TelemetryError(f"{spec.name}: first_received_delta_ms cannot be negative")
        ts = [int(batch.base_received_ms) + int(series.first_received_delta_ms)]
        if count == 1:
            if series.received_dod_ms:
                raise TelemetryError("received_dod_ms must be empty for single-sample series")
        else:
            interval = int(series.first_interval_ms)
            if interval < 0:
                raise TelemetryError(f"{spec.name}: receipt timestamps must be non-decreasing")
            ts.append(ts[0] + interval)
            if len(series.received_dod_ms) != count - 2:
                raise TelemetryError("received_dod_ms count mismatch")
            for dod in series.received_dod_ms:
                interval += int(dod)
                if interval < 0:
                    raise TelemetryError(f"{spec.name}: receipt timestamps must be non-decreasing")
                ts.append(ts[-1] + interval)

        # Reconstruct optional measurement timestamps.
        observed_times: list[int | None] = [None] * count
        if series.has_observed_at:
            if series.observed_present_bits:
                present = _unpack_bitset(bytes(series.observed_present_bits), count)
            else:
                present = [True] * count
            expected_offsets = sum(1 for flag in present if flag)
            if len(series.observed_offset_ms) != expected_offsets:
                raise TelemetryError("observed_offset_ms count does not match present mask")
            offset_iter = iter(series.observed_offset_ms)
            for idx, is_present in enumerate(present):
                if is_present:
                    observed_times[idx] = ts[idx] + int(next(offset_iter))
        elif series.observed_offset_ms or series.observed_present_bits:
            raise TelemetryError("observed timestamp fields set while has_observed_at is false")

        # Reconstruct sequences.
        seqs = [int(series.start_sequence)]
        if series.sequence_deltas:
            if len(series.sequence_deltas) != count - 1:
                raise TelemetryError("sequence_deltas count mismatch")
            for delta in series.sequence_deltas:
                seqs.append(seqs[-1] + int(delta))
        else:
            seqs.extend(seqs[0] + idx for idx in range(1, count))

        # Reconstruct qualities.
        q_kind = series.WhichOneof("quality_encoding")
        if q_kind == "uniform_quality":
            q_enum = _PB_TO_QUALITY.get(series.uniform_quality)
            if q_enum is None:
                raise TelemetryError(f"unsupported Quality enum value: {series.uniform_quality}")
            qualities = [q_enum] * count
        elif q_kind == "quality_runs":
            if len(series.quality_runs.values) != len(series.quality_runs.run_lengths):
                raise TelemetryError("quality_runs values/run_lengths length mismatch")
            _validate_run_lengths(series.quality_runs.run_lengths, count, "quality_runs")
            qualities = []
            for pb_q, run in zip(
                series.quality_runs.values, series.quality_runs.run_lengths, strict=True
            ):
                q_enum = _PB_TO_QUALITY.get(pb_q)
                if q_enum is None:
                    raise TelemetryError(f"unsupported Quality enum value: {pb_q}")
                qualities.extend([q_enum] * int(run))
        else:
            raise TelemetryError("missing quality_encoding on Series")

        # Value presence mask.
        if series.value_present_bits:
            value_present = _unpack_bitset(bytes(series.value_present_bits), count)
        else:
            value_present = [q in (Quality.VALID, Quality.STALE) for q in qualities]

        value_count = sum(1 for flag in value_present if flag)
        decoded_vals: list[bool | int | float | str] = []
        v_kind = series.WhichOneof("value_encoding")
        if value_count == 0:
            if v_kind is not None:
                raise TelemetryError("unexpected value_encoding when no samples carry values")
        else:
            if spec.value_kind == ValueKind.BOOL:
                if v_kind != "bool_runs":
                    raise TelemetryError(f"{spec.name}: expected bool_runs encoding, got {v_kind}")
                decoded_vals = list(_decode_bool_runs(series.bool_runs, value_count))
            elif spec.value_kind == ValueKind.STRING:
                if v_kind != "string_runs":
                    raise TelemetryError(
                        f"{spec.name}: expected string_runs encoding, got {v_kind}"
                    )
                decoded_vals = list(
                    _decode_string_runs(series.string_runs, value_count, limits=limits)
                )
            elif spec.value_kind in (ValueKind.INT, ValueKind.UINT):
                if v_kind != "quantized":
                    raise TelemetryError(f"{spec.name}: expected quantized encoding, got {v_kind}")
                steps = _decode_quantized_deltas(series.quantized, value_count)
                decoded_vals = [_dequantize_step(step, spec) for step in steps]
            elif spec.quantization is not None:
                if v_kind != "quantized":
                    raise TelemetryError(f"{spec.name}: expected quantized encoding, got {v_kind}")
                steps = _decode_quantized_deltas(series.quantized, value_count)
                decoded_vals = [_dequantize_step(step, spec) for step in steps]
            else:
                if v_kind != "raw_doubles":
                    raise TelemetryError(
                        f"{spec.name}: expected raw_doubles encoding, got {v_kind}"
                    )
                decoded_vals = list(_decode_raw_doubles(series.raw_doubles, value_count))

        val_iter = iter(decoded_vals)
        for idx in range(count):
            val = next(val_iter) if value_present[idx] else None
            _validate_decoded_value(qualities[idx], val, spec)
            observations.append(
                Observation(
                    name=spec.name,
                    received_at_ms=ts[idx],
                    value=val,
                    quality=qualities[idx],
                    name_kind=spec.name_kind,
                    unit=spec.unit,
                    source=spec.source,
                    acquisition=spec.acquisition,
                    observed_at_ms=observed_times[idx],
                    clock_domain=spec.clock_domain,
                    sequence=seqs[idx],
                )
            )

    return observations


def encode_dictionary_frame(
    dictionary: Dictionary,
    *,
    limits: StreamLimits = EMBEDDED_LIMITS,
) -> bytes:
    """Serialize a Dictionary as a single raw protobuf Frame for embedded/streaming transport."""
    frame = telemetry_pb2.Frame(dictionary=dictionary_to_pb(dictionary, limits=limits))
    raw = frame.SerializeToString()
    if len(raw) > limits.max_frame_bytes:
        raise TelemetryError(
            f"dictionary frame size {len(raw)} exceeds limit {limits.max_frame_bytes}"
        )
    return raw


def encode_batch_frame(
    batch: telemetry_pb2.Batch,
    *,
    limits: StreamLimits = EMBEDDED_LIMITS,
) -> bytes:
    """Serialize a Batch as a single raw protobuf Frame for embedded/streaming transport."""
    frame = telemetry_pb2.Frame(batch=batch)
    raw = frame.SerializeToString()
    if len(raw) > limits.max_frame_bytes:
        raise TelemetryError(f"batch frame size {len(raw)} exceeds limit {limits.max_frame_bytes}")
    return raw


def decode_frame(
    raw: bytes,
    *,
    limits: StreamLimits = EMBEDDED_LIMITS,
) -> telemetry_pb2.Frame:
    """Parse and validate a single raw protobuf Frame, failing closed on truncation or limits."""
    if len(raw) > limits.max_frame_bytes:
        raise TelemetryError(f"frame size {len(raw)} exceeds limit {limits.max_frame_bytes}")
    frame = telemetry_pb2.Frame()
    try:
        consumed = frame.ParseFromString(raw)
    except DecodeError as exc:
        raise TelemetryError(f"malformed protobuf Frame: {exc}") from exc
    if consumed != len(raw):
        raise TelemetryError(f"protobuf Frame had trailing bytes ({consumed} != {len(raw)})")
    if frame.WhichOneof("body") not in ("dictionary", "batch"):
        raise TelemetryError("protobuf Frame missing dictionary or batch body")
    return frame


def encode_frame_record(
    frame: telemetry_pb2.Frame,
    *,
    compress: bool = True,
    limits: StreamLimits = FILE_LIMITS,
) -> bytes:
    raw = frame.SerializeToString()
    if len(raw) > limits.max_frame_bytes:
        raise TelemetryError(f"frame size {len(raw)} exceeds limit {limits.max_frame_bytes}")
    if compress:
        if not limits.allow_compression:
            raise TelemetryError("compression is disabled by active stream limits")
        payload = zlib.compress(raw, level=6)
        flags = FLAG_ZLIB
    else:
        payload = raw
        flags = FLAG_RAW
    return struct.pack(">BI", flags, len(payload)) + payload


def _decompress_bounded(payload: bytes, max_bytes: int) -> bytes:
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(payload, max_bytes + 1)
        if len(raw) > max_bytes or decompressor.unconsumed_tail:
            raise TelemetryError(f"decompressed frame exceeds limit {max_bytes} bytes")
        tail = decompressor.flush(max_bytes - len(raw) + 1)
        if not decompressor.eof or len(raw) + len(tail) > max_bytes:
            raise TelemetryError(f"decompressed frame exceeds limit {max_bytes} bytes")
        return raw + tail
    except zlib.error as exc:
        raise TelemetryError(f"corrupt zlib frame payload: {exc}") from exc


def decode_frame_records(
    stream: BinaryIO,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> list[telemetry_pb2.Frame]:
    magic = stream.read(4)
    if magic != VTS_MAGIC:
        raise TelemetryError(f"invalid VTS magic: {magic!r}")
    frames: list[telemetry_pb2.Frame] = []
    while True:
        header = stream.read(5)
        if not header:
            break
        if len(header) != 5:
            raise TelemetryError("truncated VTS frame header")
        flags, length = struct.unpack(">BI", header)
        if length > limits.max_frame_bytes:
            raise TelemetryError(
                f"VTS frame payload length {length} exceeds limit {limits.max_frame_bytes}"
            )
        payload = stream.read(length)
        if len(payload) != length:
            raise TelemetryError("truncated VTS frame payload")
        if flags == FLAG_RAW:
            raw = payload
        elif flags == FLAG_ZLIB:
            if not limits.allow_compression:
                raise TelemetryError("compressed VTS frame rejected by active stream limits")
            raw = _decompress_bounded(payload, limits.max_frame_bytes)
        else:
            raise TelemetryError(f"unsupported VTS frame flags: {flags:#x}")
        frames.append(decode_frame(raw, limits=limits))
    return frames


def write_vts_bytes(
    dictionary: Dictionary,
    batches: Sequence[telemetry_pb2.Batch],
    *,
    compress: bool = True,
    limits: StreamLimits = FILE_LIMITS,
) -> bytes:
    out = bytearray(VTS_MAGIC)
    dict_frame = telemetry_pb2.Frame(dictionary=dictionary_to_pb(dictionary, limits=limits))
    out.extend(encode_frame_record(dict_frame, compress=compress, limits=limits))
    for batch in batches:
        batch_frame = telemetry_pb2.Frame(batch=batch)
        out.extend(encode_frame_record(batch_frame, compress=compress, limits=limits))
    return bytes(out)


def read_vts_bytes(
    data: bytes,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> tuple[Dictionary, list[Observation]]:
    frames = decode_frame_records(io.BytesIO(data), limits=limits)
    if not frames or frames[0].WhichOneof("body") != "dictionary":
        raise TelemetryError("VTS stream must begin with a Dictionary frame")
    dictionary = dictionary_from_pb(frames[0].dictionary, limits=limits)
    observations: list[Observation] = []
    for frame in frames[1:]:
        body = frame.WhichOneof("body")
        if body == "batch":
            observations.extend(decode_batch(dictionary, frame.batch, limits=limits))
        elif body == "dictionary":
            dictionary = dictionary_from_pb(frame.dictionary, limits=limits)
    return dictionary, observations


def write_zip_bytes(
    dictionary: Dictionary,
    batches: Sequence[telemetry_pb2.Batch],
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> bytes:
    # Store raw VTS frames inside ZIP_DEFLATED so deflate sees the full session without double compression.
    vts_raw = write_vts_bytes(dictionary, batches, compress=False, limits=limits)
    sample_count = sum(series.sample_count for batch in batches for series in batch.series)
    start_ms: int | None = None
    end_ms: int | None = None
    for batch in batches:
        for obs in decode_batch(dictionary, batch, limits=limits):
            start_ms = obs.received_at_ms if start_ms is None else min(start_ms, obs.received_at_ms)
            end_ms = obs.received_at_ms if end_ms is None else max(end_ms, obs.received_at_ms)

    manifest = {
        "format": "vehicle-telemetry-zip/1",
        "vehicle_id": dictionary.vehicle_id,
        "dictionary_fingerprint": dictionary.fingerprint.hex(),
        "profile_id": dictionary.profile_id,
        "profile_version": dictionary.profile_version,
        "vss_release": dictionary.vss_release,
        "batch_count": len(batches),
        "sample_count": sample_count,
        "start_received_ms": start_ms,
        "end_received_ms": end_ms,
        "signals": [
            {"id": s.id, "name": s.name, "unit": s.unit, "source": s.source}
            for s in dictionary.signals
        ],
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("session.vts", vts_raw)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return buf.getvalue()


def read_zip_bytes(
    data: bytes,
    *,
    limits: StreamLimits = FILE_LIMITS,
) -> tuple[Dictionary, list[Observation]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            if "session.vts" not in zf.namelist():
                raise TelemetryError("ZIP archive missing session.vts")
            dictionary, observations = read_vts_bytes(zf.read("session.vts"), limits=limits)
            if "manifest.json" in zf.namelist():
                try:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise TelemetryError(f"corrupt ZIP manifest.json: {exc}") from exc
                expected_fp = manifest.get("dictionary_fingerprint")
                if expected_fp and expected_fp != dictionary.fingerprint.hex():
                    raise TelemetryError("ZIP manifest fingerprint mismatch")
            return dictionary, observations
    except (zipfile.BadZipFile, zlib.error) as exc:
        raise TelemetryError(f"corrupt ZIP telemetry archive: {exc}") from exc


def write_telemetry(
    path: str | Path,
    dictionary: Dictionary,
    observations: Sequence[Observation],
    *,
    compression: str = "zlib",
    batch_size: int = 1000,
    downgrade_invalid: bool = False,
    emit_on_change: bool = False,
) -> int:
    """Encode observations and write a .vts (raw/zlib) or .zip telemetry file."""
    batches: list[telemetry_pb2.Batch] = []
    if observations:
        step = max(1, batch_size)
        for offset in range(0, len(observations), step):
            chunk = observations[offset : offset + step]
            batches.append(
                encode_batch(
                    dictionary,
                    chunk,
                    downgrade_invalid=downgrade_invalid,
                    emit_on_change=emit_on_change,
                )
            )

    if compression == "raw":
        data = write_vts_bytes(dictionary, batches, compress=False)
    elif compression == "zlib":
        data = write_vts_bytes(dictionary, batches, compress=True)
    elif compression == "zip":
        data = write_zip_bytes(dictionary, batches)
    else:
        raise TelemetryError(f"unsupported compression mode: {compression!r}")

    target = Path(path)
    target.write_bytes(data)
    return len(data)


def read_telemetry(path: str | Path) -> tuple[Dictionary, list[Observation]]:
    """Read a .vts or .zip telemetry file."""
    data = Path(path).read_bytes()
    if data[:4] == ZIP_MAGIC:
        return read_zip_bytes(data)
    if data[:4] == VTS_MAGIC:
        return read_vts_bytes(data)
    raise TelemetryError("unrecognized telemetry file format (expected VTS1 or ZIP)")


def inspect_telemetry(path: str | Path) -> dict[str, Any]:
    """Return a summary dictionary for a .vts or .zip telemetry file."""
    raw = Path(path).read_bytes()
    container = "zip" if raw[:4] == ZIP_MAGIC else "vts"
    dictionary, observations = read_zip_bytes(raw) if container == "zip" else read_vts_bytes(raw)
    counts: dict[tuple[str, str], int] = {}
    quality_counts: dict[str, int] = {}
    for obs in observations:
        key = (obs.name, obs.source)
        counts[key] = counts.get(key, 0) + 1
        quality_counts[obs.quality.value] = quality_counts.get(obs.quality.value, 0) + 1
    return {
        "container": container,
        "bytes": len(raw),
        "vehicle_id": dictionary.vehicle_id,
        "profile_id": dictionary.profile_id,
        "profile_version": dictionary.profile_version,
        "vss_release": dictionary.vss_release,
        "dictionary_fingerprint": dictionary.fingerprint.hex(),
        "signal_count": len(dictionary.signals),
        "observation_count": len(observations),
        "quality_counts": quality_counts,
        "signals": [
            {
                "id": s.id,
                "name": s.name,
                "unit": s.unit,
                "value_kind": s.value_kind.value,
                "source": s.source,
                "acquisition": s.acquisition.value,
                "samples": counts.get((s.name, s.source), 0),
            }
            for s in dictionary.signals
        ],
    }


def read_observations_jsonl(path: str | Path) -> list[Observation]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [Observation.from_dict(json.loads(line)) for line in lines if line.strip()]


def write_observations_jsonl(path: str | Path, observations: Iterable[Observation]) -> None:
    text = "".join(json.dumps(obs.to_dict(), sort_keys=True) + "\n" for obs in observations)
    Path(path).write_text(text, encoding="utf-8")
