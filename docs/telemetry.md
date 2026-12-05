# Compressed telemetry protobuf

[Overview](../README.md) · [Documentation index](README.md) · [Runtime results](document.md#runtime-results-and-discovery) · [VBO export](vbo-export.md)

The Vehicle Profile Standard defines runtime observation behavior, not a required wire protocol. This page specifies an optional, compact protobuf encoding for recording and streaming those observations—both vehicle-bus reads and external host sensors such as GNSS receivers and IMUs.

The schema lives in [`proto/vehicle_telemetry.proto`](../proto/vehicle_telemetry.proto) (`package vehicle.telemetry.v1`).

## Scope and future control

This format carries **observations only**: canonical VSS properties and named queries, with value, unit, source, acquisition kind, receipt time, optional measurement time, clock domain, monotonic sequence, and quality (`VALID`, `STALE`, `INVALID`, `UNAVAILABLE`).

Actuator writes (`set`) and named commands (`invoke`) are intentionally separate. `Frame` reserves field numbers `10` through `19` for a future companion control schema (`Command` and `Execution`). Consistent with [runtime semantics](document.md#runtime-results-and-discovery), a write acknowledgement is never encoded as an observation.

## Wire structure

A telemetry stream is a sequence of `Frame` messages:

1. A **`Dictionary`** frame sent once per session. It maps dense `uint32` signal IDs to static metadata so strings never repeat per sample, and carries a SHA-256 `fingerprint` over its canonical contents.
2. One or more **`Batch`** frames. Every batch echoes `dictionary_fingerprint`; decoders MUST reject a batch whose fingerprint does not match the active dictionary.

### Dictionary and host signals

Each `SignalSpec` in `Dictionary.signals` declares:

| Field | Meaning |
|---|---|
| `id` | Dense `uint32` identifier unique within the dictionary |
| `name` | Canonical VSS path (e.g. `Vehicle.Speed`) or named query |
| `name_kind` | `PROPERTY` or `QUERY` |
| `unit` | Canonical VSS catalog or query unit; empty if unitless |
| `value_kind` | `BOOL`, `INT`, `UINT`, `FLOAT`, or `STRING` |
| `source` | Acquisition source label (e.g. `can0:60D`, `query:engine`, `host.gnss`, `host.imu`) |
| `acquisition` | `SIGNAL`, `QUERY`, `STATIC`, or `HOST` |
| `clock_domain` | Clock reference label (e.g. `host-utc`, `gnss-utc`, `ecu-monotonic`) |
| `quantization` | Optional fixed-point decimal grid. `origin` and `scale` are integers, `scale` > 0, `exponent` in [-18, 18]: `value = (origin + step * scale) * 10^exponent` |
| `constraints` | Optional numeric `min`, `max`, `step` in canonical units |
| `max_age_ms` | Optional freshness bound from the profile (`0` = unspecified) |

When building a dictionary from a composed vehicle profile package:

- `unit` and `value_kind` come from the pinned VSS 6.1 catalog (or the query declaration).
- Numeric `read.constraints` populate `constraints`, and a declared `step` supplies `quantization` (`Quantization.from_decimal(min or 0, step)`).

### Canonical dictionary fingerprint (`VTD1`)

`Dictionary.fingerprint` is `SHA-256` over a fixed big-endian binary layout so embedded C/Rust devices and host decoders compute identical fingerprints without JSON serialization or float-to-string formatting:

1. 4-byte version tag: ASCII `"VTD1"`.
2. Length-prefixed UTF-8 strings (`uint32_be(len) || utf8`) for `vehicle_id`, `profile_id`, `profile_version`, and `vss_release`.
3. `uint32_be(signal_count)`, followed by each `SignalSpec` sorted ascending by `id`:
   - `uint32_be(id)`, `str(name)`, `uint8(name_kind)`, `str(unit)`, `uint8(value_kind)`, `str(source)`, `uint8(acquisition)`, `str(clock_domain)`, `uint32_be(max_age_ms)`.
   - `uint8(has_quantization)`; if `1`, `int64_be(origin) || int64_be(scale) || int32_be(exponent)`.
   - `uint8(constraint_flags)` (`bit 0 = min`, `bit 1 = max`, `bit 2 = step`), followed by each present IEEE-754 `float64_be` (with `-0.0` normalized to `+0.0`).

External host sensors (phone GPS, Dragy, RaceBox, or an external IMU) are not CAN bindings in the vehicle package. They are declared in the dictionary with `acquisition = HOST`, standard VSS 6.1 paths, and canonical catalog units:

| Host signal | VSS 6.1 path | Unit | Default grid scale |
|---|---|---|---|
| Latitude | `Vehicle.CurrentLocation.Latitude` | `degrees` | `1e-7` |
| Longitude | `Vehicle.CurrentLocation.Longitude` | `degrees` | `1e-7` |
| Altitude | `Vehicle.CurrentLocation.Altitude` | `m` | `1e-3` |
| Heading | `Vehicle.CurrentLocation.Heading` | `degrees` | `1e-2` |
| Horizontal / vertical accuracy | `Vehicle.CurrentLocation.{Horizontal,Vertical}Accuracy` | `m` | `1e-3` |
| GNSS fix type | `Vehicle.CurrentLocation.GNSSReceiver.FixType` | *(none)* | *(string)* |
| Longitudinal / lateral / vertical acceleration | `Vehicle.Acceleration.{Longitudinal,Lateral,Vertical}` | `m/s^2` | `1e-3` |
| Roll / pitch / yaw rate | `Vehicle.AngularVelocity.{Roll,Pitch,Yaw}` | `degrees/s` | `1e-2` |
| Roll / pitch / yaw attitude | `Vehicle.Orientation.{Roll,Pitch,Yaw}` | `degrees` | `1e-2` |

Host IMU readings MUST be rotated into the ISO 8855 vehicle frame (X forward, Y left, Z up) and converted to `m/s^2` and `degrees/s` before encoding.

### Columnar `Batch` and `Series` compression

Grouping samples by signal (`Series`) rather than interleaving heterogeneous records lets both protobuf varints and outer `zlib`/`zip` compression collapse repeated values and steady intervals:

- **Delta-of-delta receipt timestamps:** `Batch.base_received_ms` sets the batch origin in Unix milliseconds. Each `Series` stores `first_received_delta_ms`, `first_interval_ms`, and packed `sint64` second deltas (`received_dod_ms`). Steady 10–100 Hz sensors produce mostly `0` and `±1` single-byte entries.
- **Optional measurement timestamps (`observed_at`):** Stored as signed millisecond offsets from each sample's `received_at` (`observed_offset_ms`), with an optional bitset (`observed_present_bits`) when only some samples carry measurement time. When `has_observed_at` is `false`, `observed_at` decodes as absent; receipt time MUST NOT be fabricated as measurement time.
- **Quantized deltas + RLE (`QuantizedDeltas`):** Numbers on a quantization grid (or integer signals) are stored as `first_step` plus packed ZigZag `sint64` deltas (`step_deltas`). Repeated values (`0`) and small changes (`|Δ| <= 63`) encode as 1 byte. When runs of identical values occur, optional `run_lengths` RLE-encodes consecutive repeats.
- **Booleans (`BoolRuns`) and strings (`StringRuns`):** Booleans encode as `initial_value` plus alternating `run_lengths`. Strings encode as unique run values plus optional `run_lengths`. Unquantized floats use packed `double` (`RawDoubles`), also with optional `run_lengths`.
- **Quality (`uniform_quality` or `quality_runs`):** All-`VALID` series store a single enum; mixed series store RLE quality runs.
- **Quantized samples:** The encoder snaps a finite numeric sample to the nearest quantization step and stores that step as `VALID`, whether or not `constraints.step` is set. Ties round half away from zero (`1.25` on a `0.1` grid becomes `1.3`, and `-1.25` becomes `-1.3`). `min` and `max` are checked against the snapped value, and a snapped value outside that range MUST NOT be clamped. With `downgrade_invalid=True` (recommended for live streaming), the encoder records out-of-range, non-finite, and wrongly typed samples with `quality = INVALID` and no value. A live profile read still rejects an off-step observation; see [decoding constraints](document.md#passive-signals-and-active-queries).
- **Optional emit-on-change with heartbeat:** Encoders MAY suppress consecutive identical values (within the signal's quantization grid) while still emitting a sample whenever `max_age_ms` elapses. Non-contiguous sequence numbers are preserved via `sequence_deltas`.
- **Fail-closed decoding:** Decoders MUST verify full protobuf consumption, reject `*_UNSPECIFIED` or unknown enums, enforce exact presence bitset lengths (with zeroed trailing padding bits), reject zero or mismatched run lengths before allocating, require `value_encoding` to match `SignalSpec.value_kind`, reject backwards receipt timestamps, reject non-finite `RawDoubles`, and re-validate decoded values against `constraints`.

## Embedded and MQTT streaming profile

For live MCU/gateway streaming over MQTT, each MQTT message carries one raw serialized `vehicle.telemetry.v1.Frame` (no `VTS1` header, no `zlib`, no `.zip`):

- `vehicle/{vehicle_id}/telemetry/dict` — QoS 1, **retained**. Payload is a `Frame` with `body = dictionary`.
- `vehicle/{vehicle_id}/telemetry/batch` — QoS 0 or 1. Payload is a `Frame` with `body = batch`.

Flush batches when either the encoded frame reaches the size cap or the batch window elapses (default 1000 ms). Subscribers should retain recent dictionaries by fingerprint so in-flight batches still decode across a dictionary rotation, and track `start_sequence`/`sequence_deltas` to detect QoS 0 drops.

Default `EMBEDDED_LIMITS` enforced on both encode and decode:

| Limit | Embedded / MQTT cap | File (`.vts`/`.zip`) cap |
|---|---|---|
| Encoded / decompressed frame | 32 KiB | 4 MiB |
| Signals per dictionary | 256 | 4096 |
| Samples per series | 256 | 65536 |
| UTF-8 string field / value | 128 bytes | 1024 bytes |
| Per-frame `zlib` compression | Disallowed | Allowed (bounded decompression) |

## Container formats (`.vts` and `.zip`)

### Framed stream (`.vts`)

A `.vts` file is crash-safe and streamable:

```text
+--------+-------+----------+-----------------+-------+----------+-----------------+
| "VTS1" | flags | len (BE) | Frame payload   | flags | len (BE) | Frame payload   | ...
| 4 B    | 1 B   | 4 B      | len bytes       | 1 B   | 4 B      | len bytes       |
+--------+-------+----------+-----------------+-------+----------+-----------------+
```

- `flags = 0x00`: raw serialized `vehicle.telemetry.v1.Frame`.
- `flags = 0x01`: `zlib`-compressed `vehicle.telemetry.v1.Frame`.

Each flushed batch record is independently decodable.

### Whole-session archive (`.zip`)

For archival or upload after a drive, a session MAY be wrapped in a standard `ZIP_DEFLATED` `.zip` container containing:

- `session.vts` — raw-framed (`flags = 0x00`) `.vts` stream so the outer ZIP compressor sees the full session dictionary without double compression.
- `manifest.json` — session summary (`format`, `vehicle_id`, `dictionary_fingerprint`, `profile_id`, `profile_version`, `vss_release`, `batch_count`, `sample_count`, `start_received_ms`, `end_received_ms`, and `signals`).

## CLI reference

The `vprofile telemetry` commands work offline on JSONL observation files and `.vts`/`.zip` archives (no bus I/O):

```sh
# Pack observation JSONL using a vehicle profile plus host GNSS/IMU presets
uv run --project tools vprofile telemetry pack observations.jsonl -o session.vts --package examples/universal-obd --host-sensors

# Pack as a whole-session ZIP archive with emit-on-change suppression
uv run --project tools vprofile telemetry pack observations.jsonl -o session.zip --compression zip --emit-on-change

# Unpack back to JSONL observations
uv run --project tools vprofile telemetry unpack session.zip -o unpacked.jsonl

# Inspect dictionary, sample counts, and compression summary
uv run --project tools vprofile telemetry inspect session.zip

# Export valid numeric signals to Racelogic .vbo
uv run --project tools vprofile telemetry to-vbo session.zip -o session.vbo
```

## Related pages

[Runtime results and discovery](document.md#runtime-results-and-discovery) · [VBO export](vbo-export.md) · [VSS paths and semantics](vss.md)
