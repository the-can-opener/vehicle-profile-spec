"""Tests for the compressed protobuf telemetry codec, containers, and CLI."""

import io
import json
import math
import struct
import zipfile
import zlib
from pathlib import Path

import pytest
from click.testing import CliRunner
from vehicle_profile_tools import telemetry_pb2
from vehicle_profile_tools.cli import cli
from vehicle_profile_tools.resolve import resolve
from vehicle_profile_tools.telemetry import (
    EMBEDDED_LIMITS,
    FLAG_RAW,
    FLAG_ZLIB,
    VTS_MAGIC,
    Acquisition,
    Constraints,
    Dictionary,
    NameKind,
    Observation,
    Quality,
    Quantization,
    SignalSpec,
    StreamLimits,
    TelemetryError,
    ValueKind,
    build_dictionary,
    decode_batch,
    decode_frame,
    dictionary_from_pb,
    dictionary_to_pb,
    encode_batch,
    encode_batch_frame,
    encode_dictionary_frame,
    host_sensor_signals,
    infer_dictionary,
    inspect_telemetry,
    read_telemetry,
    read_vts_bytes,
    read_zip_bytes,
    write_observations_jsonl,
    write_telemetry,
    write_vts_bytes,
    write_zip_bytes,
)

ROOT = Path(__file__).resolve().parents[1]


def test_build_dictionary_from_profile_and_host_sensors():
    doc = resolve([ROOT / "examples/universal-obd"])
    dictionary = build_dictionary("veh-1", document=doc, include_host_sensors=True)
    names = {s.name for s in dictionary.signals}
    assert "Vehicle.Speed" in names
    assert "Vehicle.Powertrain.CombustionEngine.Speed" in names
    assert "SUPPORTED_PIDS_01_20" not in names
    assert "Vehicle.CurrentLocation.Latitude" in names
    assert "Vehicle.Acceleration.Longitudinal" in names
    assert "Vehicle.AngularVelocity.Yaw" in names
    assert len(dictionary.fingerprint) == 32
    rpm = next(s for s in dictionary.signals if s.name == "Vehicle.Powertrain.CombustionEngine.Speed")
    assert rpm.value_kind == ValueKind.FLOAT
    assert rpm.quantization == Quantization.from_decimal(0, 0.25)
    speed = next(s for s in dictionary.signals if s.name == "Vehicle.Speed" and s.source.startswith("query:"))
    assert speed.quantization == Quantization.from_decimal(0, 1)


def test_profile_float_decode_quantizes_and_delta_encodes_steering():
    doc = resolve([ROOT / "examples/nissan-versa"])
    dictionary = build_dictionary("veh-steer", document=doc)
    steering = next(s for s in dictionary.signals if s.name == "Vehicle.Chassis.SteeringWheel.Angle")
    assert steering.value_kind == ValueKind.FLOAT
    assert steering.quantization == Quantization.from_decimal(0, 0.1)

    observations = [
        Observation(
            name=steering.name,
            received_at_ms=1_764_151_200_000 + i * 100,
            value=-12.3 + i * 0.1,
            source=steering.source,
            sequence=i + 1,
        )
        for i in range(5)
    ]
    batch = encode_batch(dictionary, observations)
    series = next(s for s in batch.series if s.signal_id == steering.id)
    assert series.WhichOneof("value_encoding") == "quantized"
    assert list(series.quantized.step_deltas) == [1, 1, 1, 1]
    decoded = decode_batch(dictionary, batch)
    assert [round(o.value, 1) for o in decoded] == [-12.3, -12.2, -12.1, -12.0, -11.9]


def test_roundtrip_quantized_profile_and_host_gps_imu():
    dictionary = Dictionary(
        vehicle_id="test-car",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature",
                unit="celsius",
                value_kind=ValueKind.FLOAT,
                source="dbc:main:CLIMATE_STATUS.DRIVER_TEMPERATURE_SETTING",
                acquisition=Acquisition.SIGNAL,
                quantization=Quantization.from_decimal(16, 0.5),
                constraints=Constraints(min=16.0, max=30.0, step=0.5),
            ),
            SignalSpec(
                id=2,
                name="Vehicle.CurrentLocation.Latitude",
                unit="degrees",
                value_kind=ValueKind.FLOAT,
                source="host.gnss",
                acquisition=Acquisition.HOST,
                clock_domain="gnss-utc",
                quantization=Quantization(0, 1, -7),
                constraints=Constraints(min=-90.0, max=90.0),
            ),
            SignalSpec(
                id=3,
                name="Vehicle.Cabin.IsCentralLockEngaged",
                value_kind=ValueKind.BOOL,
                source="can0:60D",
                acquisition=Acquisition.SIGNAL,
            ),
            SignalSpec(
                id=4,
                name="Vehicle.VehicleIdentification.VIN",
                value_kind=ValueKind.STRING,
                source="query:engine",
                acquisition=Acquisition.QUERY,
            ),
            SignalSpec(
                id=5,
                name="Vehicle.Speed",
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source="can0:100",
                acquisition=Acquisition.SIGNAL,
                # Unquantized raw double fallback.
            ),
        ),
    )

    t0 = 1_764_151_200_000
    observations = [
        # Step-grid float without observed_at (must remain None).
        Observation(
            name="Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature",
            received_at_ms=t0 + i * 100,
            value=20.0 + (i % 3) * 0.5,
            source="dbc:main:CLIMATE_STATUS.DRIVER_TEMPERATURE_SETTING",
            sequence=10 + i,
        )
        for i in range(6)
    ]
    # Jittered 25 Hz GNSS latitude with measurement timestamps.
    gnss_intervals = [0, 40, 80, 121, 160, 200]
    for idx, dt in enumerate(gnss_intervals):
        observations.append(
            Observation(
                name="Vehicle.CurrentLocation.Latitude",
                received_at_ms=t0 + dt,
                observed_at_ms=t0 + dt - 12,
                value=round(37.7749000 + idx * 0.0000123, 7),
                source="host.gnss",
                acquisition=Acquisition.HOST,
                clock_domain="gnss-utc",
                sequence=100 + idx,
            )
        )
    # Repeated booleans (RLE).
    for idx in range(10):
        observations.append(
            Observation(
                name="Vehicle.Cabin.IsCentralLockEngaged",
                received_at_ms=t0 + idx * 50,
                value=idx >= 7,
                source="can0:60D",
                sequence=idx,
            )
        )
    # Repeated string + mixed observed_at presence.
    observations.extend(
        [
            Observation(
                name="Vehicle.VehicleIdentification.VIN",
                received_at_ms=t0,
                observed_at_ms=None,
                value="1N4AL3AP8JC123456",
                source="query:engine",
                acquisition=Acquisition.QUERY,
                sequence=1,
            ),
            Observation(
                name="Vehicle.VehicleIdentification.VIN",
                received_at_ms=t0 + 1000,
                observed_at_ms=t0 + 995,
                value="1N4AL3AP8JC123456",
                source="query:engine",
                acquisition=Acquisition.QUERY,
                sequence=2,
            ),
        ]
    )
    # Unquantized raw doubles with repeats and mixed quality.
    observations.extend(
        [
            Observation(
                name="Vehicle.Speed",
                received_at_ms=t0,
                value=88.125,
                quality=Quality.VALID,
                source="can0:100",
                sequence=1,
            ),
            Observation(
                name="Vehicle.Speed",
                received_at_ms=t0 + 100,
                value=88.125,
                quality=Quality.STALE,
                source="can0:100",
                sequence=2,
            ),
            Observation(
                name="Vehicle.Speed",
                received_at_ms=t0 + 200,
                value=None,
                quality=Quality.UNAVAILABLE,
                source="can0:100",
                sequence=3,
            ),
        ]
    )

    batch = encode_batch(dictionary, observations)
    raw_vts = write_vts_bytes(dictionary, [batch], compress=False)
    decoded_dict, decoded = read_vts_bytes(raw_vts)
    assert decoded_dict == dictionary

    by_sig_orig = sorted(observations, key=lambda o: (o.name, o.source, o.sequence))
    by_sig_dec = sorted(decoded, key=lambda o: (o.name, o.source, o.sequence))
    assert len(by_sig_dec) == len(by_sig_orig)

    for orig, dec in zip(by_sig_orig, by_sig_dec, strict=True):
        assert dec.name == orig.name
        assert dec.received_at_ms == orig.received_at_ms
        assert dec.observed_at_ms == orig.observed_at_ms
        assert dec.quality == orig.quality
        assert dec.sequence == orig.sequence
        if isinstance(orig.value, float):
            assert dec.value == pytest.approx(orig.value, abs=1e-7)
        else:
            assert dec.value == orig.value


def test_off_grid_snaps_and_out_of_range_never_clamped():
    dictionary = Dictionary(
        vehicle_id="veh-grid",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Powertrain.CombustionEngine.Speed",
                unit="rpm",
                value_kind=ValueKind.FLOAT,
                source="can0:180",
                quantization=Quantization.from_decimal(0, 0.5),
                constraints=Constraints(min=0.0, max=8000.0, step=0.5),
            ),
        ),
    )

    off_grid = Observation(
        name="Vehicle.Powertrain.CombustionEngine.Speed",
        received_at_ms=1000,
        value=1200.25,  # Halfway between 1200.0 and 1200.5; half away from zero.
        source="can0:180",
        sequence=1,
    )
    out_of_range = Observation(
        name="Vehicle.Powertrain.CombustionEngine.Speed",
        received_at_ms=1100,
        value=9500.0,  # Above max 8000.
        source="can0:180",
        sequence=2,
    )
    snaps_out_of_range = Observation(
        name="Vehicle.Powertrain.CombustionEngine.Speed",
        received_at_ms=1150,
        value=8000.4,  # Nearest step is 8000.5, still above max.
        source="can0:180",
        sequence=3,
    )

    decoded_snap = decode_batch(dictionary, encode_batch(dictionary, [off_grid]))
    assert decoded_snap[0].quality == Quality.VALID
    assert decoded_snap[0].value == 1200.5

    with pytest.raises(TelemetryError, match="above max"):
        encode_batch(dictionary, [out_of_range])
    with pytest.raises(TelemetryError, match="above max"):
        encode_batch(dictionary, [snaps_out_of_range])

    valid = Observation(
        name="Vehicle.Powertrain.CombustionEngine.Speed",
        received_at_ms=1200,
        value=2500.5,
        source="can0:180",
        sequence=4,
    )
    batch = encode_batch(
        dictionary,
        [off_grid, out_of_range, snaps_out_of_range, valid],
        downgrade_invalid=True,
    )
    decoded = decode_batch(dictionary, batch)
    assert [o.quality for o in decoded] == [
        Quality.VALID,
        Quality.INVALID,
        Quality.INVALID,
        Quality.VALID,
    ]
    assert [o.value for o in decoded] == [1200.5, None, None, 2500.5]


def test_emit_on_change_with_max_age_heartbeat():
    dictionary = Dictionary(
        vehicle_id="veh-hb",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Speed",
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source="can0:100",
                quantization=Quantization.from_decimal(0, 0.1),
                max_age_ms=500,
            ),
        ),
    )
    # 11 samples at 100 ms: constant 50.0 km/h from t=0..700, changes to 52.0 at t=800, constant to t=1000.
    obs = [
        Observation(
            name="Vehicle.Speed",
            received_at_ms=10_000 + i * 100,
            value=50.0 if i < 8 else 52.0,
            source="can0:100",
            sequence=100 + i,
        )
        for i in range(11)
    ]
    batch = encode_batch(dictionary, obs, emit_on_change=True)
    decoded = decode_batch(dictionary, batch)
    # Kept: i=0 (first), i=5 (heartbeat at +500 ms), i=8 (changed to 52.0).
    assert [o.sequence for o in decoded] == [100, 105, 108]
    assert [o.received_at_ms for o in decoded] == [10_000, 10_500, 10_800]
    assert [o.value for o in decoded] == [50.0, 50.0, 52.0]


def test_dictionary_fingerprint_mismatch_rejected():
    dict_a = Dictionary(
        vehicle_id="veh-a",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Speed",
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source="can0:100",
            ),
        ),
    )
    dict_b = Dictionary(
        vehicle_id="veh-b",
        signals=dict_a.signals,
    )
    batch = encode_batch(
        dict_a,
        [Observation(name="Vehicle.Speed", received_at_ms=1000, value=60.0, source="can0:100")],
    )
    with pytest.raises(TelemetryError, match="fingerprint mismatch"):
        decode_batch(dict_b, batch)

    # Also check tampered ZIP manifest fingerprint.
    zip_data = write_zip_bytes(dict_a, [batch])
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_data), "r") as src, zipfile.ZipFile(buf, "w") as dst:
        dst.writestr("session.vts", src.read("session.vts"))
        manifest = json.loads(src.read("manifest.json").decode("utf-8"))
        manifest["dictionary_fingerprint"] = "00" * 32
        dst.writestr("manifest.json", json.dumps(manifest))
    with pytest.raises(TelemetryError, match="manifest fingerprint mismatch"):
        read_zip_bytes(buf.getvalue())


def test_compression_size_vts_zlib_and_zip_vs_jsonl(tmp_path):
    dictionary = Dictionary(
        vehicle_id="track-car",
        signals=tuple(host_sensor_signals(include_gnss_speed=True)),
    )
    t0 = 1_764_151_200_000
    observations: list[Observation] = []
    # 5 seconds at 25 Hz GPS + 100 Hz IMU (constant cruise with small deltas).
    for i in range(125):
        ts = t0 + i * 40
        observations.extend(
            [
                Observation(
                    name="Vehicle.CurrentLocation.Latitude",
                    received_at_ms=ts,
                    observed_at_ms=ts - 5,
                    value=round(37.7749000 + i * 0.0000040, 7),
                    source="host.gnss",
                    acquisition=Acquisition.HOST,
                    clock_domain="gnss-utc",
                    sequence=i,
                ),
                Observation(
                    name="Vehicle.CurrentLocation.Longitude",
                    received_at_ms=ts,
                    observed_at_ms=ts - 5,
                    value=round(-122.4194000 - i * 0.0000020, 7),
                    source="host.gnss",
                    acquisition=Acquisition.HOST,
                    clock_domain="gnss-utc",
                    sequence=i,
                ),
                Observation(
                    name="Vehicle.Speed",
                    received_at_ms=ts,
                    observed_at_ms=ts - 5,
                    value=100.0 + (i % 2) * 0.05,
                    source="host.gnss",
                    acquisition=Acquisition.HOST,
                    clock_domain="gnss-utc",
                    sequence=i,
                ),
            ]
        )
    for i in range(500):
        ts = t0 + i * 10
        observations.append(
            Observation(
                name="Vehicle.Acceleration.Longitudinal",
                received_at_ms=ts,
                observed_at_ms=ts - 2,
                value=0.0 if i < 250 else round(0.01 * (i - 250), 3),
                source="host.imu",
                acquisition=Acquisition.HOST,
                sequence=i,
            )
        )

    jsonl_path = tmp_path / "obs.jsonl"
    vts_zlib_path = tmp_path / "session.vts"
    zip_path = tmp_path / "session.zip"
    write_observations_jsonl(jsonl_path, observations)
    zlib_bytes = write_telemetry(vts_zlib_path, dictionary, observations, compression="zlib")
    zip_bytes = write_telemetry(zip_path, dictionary, observations, compression="zip")
    jsonl_bytes = jsonl_path.stat().st_size

    # Columnar delta + RLE + zlib/zip should beat JSONL by well over 10x.
    assert zlib_bytes < jsonl_bytes / 10
    assert zip_bytes < jsonl_bytes / 10

    dec_dict, dec_obs = read_telemetry(zip_path)
    assert dec_dict.fingerprint == dictionary.fingerprint
    assert len(dec_obs) == len(observations)


def test_cli_pack_unpack_inspect(tmp_path):
    t0 = 1_764_151_200_000
    obs = [
        Observation(
            name="Vehicle.Speed",
            name_kind=NameKind.PROPERTY,
            received_at_ms=t0 + i * 100,
            value=50.0 + i,
            source="query:engine",
            acquisition=Acquisition.QUERY,
            sequence=i,
        )
        for i in range(5)
    ]
    in_jsonl = tmp_path / "in.jsonl"
    out_zip = tmp_path / "out.zip"
    out_jsonl = tmp_path / "out.jsonl"
    write_observations_jsonl(in_jsonl, obs)

    runner = CliRunner()
    pack_res = runner.invoke(
        cli,
        [
            "telemetry",
            "pack",
            str(in_jsonl),
            "-o",
            str(out_zip),
            "--package",
            str(ROOT / "examples/universal-obd"),
            "--host-sensors",
            "--compression",
            "zip",
        ],
    )
    assert pack_res.exit_code == 0, pack_res.output
    pack_json = json.loads(pack_res.output)
    assert pack_json["compression"] == "zip"
    assert pack_json["observations"] == 5

    inspect_res = runner.invoke(cli, ["telemetry", "inspect", str(out_zip)])
    assert inspect_res.exit_code == 0, inspect_res.output
    summary = json.loads(inspect_res.output)
    assert summary["container"] == "zip"
    assert summary["observation_count"] == 5
    assert inspect_telemetry(out_zip)["dictionary_fingerprint"] == summary["dictionary_fingerprint"]

    unpack_res = runner.invoke(cli, ["telemetry", "unpack", str(out_zip), "-o", str(out_jsonl)])
    assert unpack_res.exit_code == 0, unpack_res.output
    lines = [json.loads(line) for line in out_jsonl.read_text().splitlines() if line.strip()]
    assert [row["value"] for row in lines] == [50.0, 51.0, 52.0, 53.0, 54.0]


def test_infer_dictionary_for_unmapped_query():
    obs = [
        Observation(
            name="SUPPORTED_PIDS_01_20",
            name_kind=NameKind.QUERY,
            received_at_ms=1000,
            value="BE1FA813",
            source="query:engine",
            acquisition=Acquisition.QUERY,
        )
    ]
    d = infer_dictionary("veh-q", obs)
    assert d.signals[0].value_kind == ValueKind.STRING
    decoded = decode_batch(d, encode_batch(d, obs))
    assert decoded[0].value == "BE1FA813"


GOLDEN_FINGERPRINT_HEX = "44530d45e7893d5a9a0438a22e7de9927fc42d9da6fa1f1bf99291f21dd85caa"
GOLDEN_DICT_FRAME_HEX = (
    "0aee030a2044530d45e7893d5a9a0438a22e7de9927fc42d9da6fa1f1bf99291f21dd85caa"
    "12066563752d30311a570801120d56656869636c652e5370656564180122046b6d2f682804"
    "320863616e303a31303038014208686f73742d7574634a04100a1803521b09000000000000"
    "0000110000000000c07240199a9999999999a93f58f4031a5d0802122b56656869636c652e"
    "506f776572747261696e2e5472616e736d697373696f6e2e43757272656e74476561721801"
    "2802320863616e303a31313038014208686f73742d757463521209000000000000f0bf1100"
    "000000000024401a5e0803122356656869636c652e436861737369732e4272616b652e5065"
    "64616c506f736974696f6e1801220770657263656e742803320863616e303a313230380142"
    "08686f73742d75746352120900000000000000001100000000000059401a40080412225665"
    "6869636c652e436162696e2e497343656e7472616c4c6f636b456e67616765641801280132"
    "0863616e303a36304438014208686f73742d7574631a4b0805122c56656869636c652e4375"
    "7272656e744c6f636174696f6e2e474e535352656365697665722e46697854797065180128"
    "053209686f73742e676e737338044208676e73732d757463220f6578616d706c652e636f6d"
    "706163742a05312e302e303203362e31"
)
GOLDEN_BATCH_FRAME_HEX = (
    "1299010a2044530d45e7893d5a9a0438a22e7de9927fc42d9da6fa1f1bf99291f21dd85caa"
    "108092ecfcab331a1908011001180228c80138014202090958016a0608d00f1201021a1208"
    "02100a180228c80158016a0508011201041a1008031001180228c80158016a031201321a11"
    "08041001180228c80158017a04120201011a1a08051001180228c80162080a020104120201"
    "018201040a023344"
)


def test_golden_vectors_cross_language_compatibility():
    dict_frame = decode_frame(bytes.fromhex(GOLDEN_DICT_FRAME_HEX), limits=EMBEDDED_LIMITS)
    assert dict_frame.WhichOneof("body") == "dictionary"
    decoded_dict = dictionary_from_pb(dict_frame.dictionary, limits=EMBEDDED_LIMITS)
    assert decoded_dict.fingerprint.hex() == GOLDEN_FINGERPRINT_HEX
    assert (
        encode_dictionary_frame(decoded_dict, limits=EMBEDDED_LIMITS).hex() == GOLDEN_DICT_FRAME_HEX
    )

    batch_frame = decode_frame(bytes.fromhex(GOLDEN_BATCH_FRAME_HEX), limits=EMBEDDED_LIMITS)
    assert batch_frame.WhichOneof("body") == "batch"
    decoded_obs = decode_batch(decoded_dict, batch_frame.batch, limits=EMBEDDED_LIMITS)
    assert len(decoded_obs) == 10
    by_name = {(o.name, o.sequence): (o.value, o.quality, o.observed_at_ms) for o in decoded_obs}
    t0 = 1_764_151_200_000
    assert by_name[("Vehicle.Speed", 1)] == (50.0, Quality.VALID, t0 - 5)
    assert by_name[("Vehicle.Speed", 2)] == (50.05, Quality.VALID, t0 + 95)
    assert by_name[("Vehicle.Powertrain.Transmission.CurrentGear", 10)] == (-1, Quality.VALID, None)
    assert by_name[("Vehicle.Powertrain.Transmission.CurrentGear", 11)] == (1, Quality.VALID, None)
    assert by_name[("Vehicle.Chassis.Brake.PedalPosition", 1)] == (0, Quality.VALID, None)
    assert by_name[("Vehicle.Chassis.Brake.PedalPosition", 2)] == (25, Quality.VALID, None)
    assert by_name[("Vehicle.Cabin.IsCentralLockEngaged", 1)] == (False, Quality.VALID, None)
    assert by_name[("Vehicle.Cabin.IsCentralLockEngaged", 2)] == (True, Quality.VALID, None)
    assert by_name[("Vehicle.CurrentLocation.GNSSReceiver.FixType", 1)] == (
        "3D",
        Quality.VALID,
        None,
    )
    assert by_name[("Vehicle.CurrentLocation.GNSSReceiver.FixType", 2)] == (
        None,
        Quality.UNAVAILABLE,
        None,
    )

    reencoded = encode_batch_frame(
        encode_batch(decoded_dict, decoded_obs, limits=EMBEDDED_LIMITS),
        limits=EMBEDDED_LIMITS,
    )
    assert reencoded.hex() == GOLDEN_BATCH_FRAME_HEX


def test_fixed_point_quantization_snaps_without_constraints_step():
    q = Quantization.from_decimal(16.0, 0.5)
    assert q == Quantization(origin=160, scale=5, exponent=-1)
    assert Quantization.from_decimal(0.0, 1e-7) == Quantization(0, 1, -7)

    with pytest.raises(TelemetryError):
        Quantization(0, 0, 0)
    with pytest.raises(TelemetryError):
        Quantization(0, 1, -19)
    with pytest.raises(TelemetryError):
        Quantization(0, 1, 19)

    tenth = Dictionary(
        vehicle_id="veh-tenth",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Speed",
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source="can0:100",
                quantization=Quantization.from_decimal(0, "0.1"),
            ),
        ),
    )

    def _speed(value: float) -> float | None:
        obs = Observation(
            name="Vehicle.Speed",
            received_at_ms=1000,
            value=value,
            source="can0:100",
        )
        return decode_batch(tenth, encode_batch(tenth, [obs]))[0].value

    assert _speed(1.24) == pytest.approx(1.2)
    assert _speed(1.26) == pytest.approx(1.3)
    assert _speed(1.25) == pytest.approx(1.3)
    assert _speed(-1.25) == pytest.approx(-1.3)

    dictionary = Dictionary(
        vehicle_id="veh-strict-grid",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.CurrentLocation.Latitude",
                unit="degrees",
                value_kind=ValueKind.FLOAT,
                source="host.gnss",
                acquisition=Acquisition.HOST,
                quantization=Quantization(0, 1, -7),
                # No constraints.step: the quantization grid still snaps off-grid values.
                constraints=Constraints(min=-90.0, max=90.0),
            ),
        ),
    )
    off_grid = Observation(
        name="Vehicle.CurrentLocation.Latitude",
        received_at_ms=1000,
        value=37.77490005,  # Halfway on the 1e-7 grid; half away from zero.
        source="host.gnss",
        acquisition=Acquisition.HOST,
    )
    decoded = decode_batch(dictionary, encode_batch(dictionary, [off_grid]))
    assert decoded[0].quality == Quality.VALID
    assert decoded[0].value == pytest.approx(37.7749001)
    again = decode_batch(dictionary, encode_batch(dictionary, decoded))
    assert again[0].value == decoded[0].value

    above = Observation(
        name="Vehicle.CurrentLocation.Latitude",
        received_at_ms=1000,
        value=90.00000006,  # Snaps to 90.0000001, still above max.
        source="host.gnss",
        acquisition=Acquisition.HOST,
    )
    with pytest.raises(TelemetryError, match="above max"):
        encode_batch(dictionary, [above])
    downgraded = decode_batch(dictionary, encode_batch(dictionary, [above], downgrade_invalid=True))
    assert downgraded[0].quality == Quality.INVALID
    assert downgraded[0].value is None


def test_int_uint_roundtrip_and_overflow_rejection():
    dictionary = Dictionary(
        vehicle_id="veh-int",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Powertrain.Transmission.CurrentGear",
                value_kind=ValueKind.INT,
                source="can0:1",
            ),
            SignalSpec(
                id=2,
                name="Vehicle.Chassis.Brake.PedalPosition",
                value_kind=ValueKind.UINT,
                source="can0:2",
            ),
        ),
    )
    obs = [
        Observation(
            name="Vehicle.Powertrain.Transmission.CurrentGear",
            received_at_ms=1000,
            value=-2,
            source="can0:1",
            sequence=1,
        ),
        Observation(
            name="Vehicle.Powertrain.Transmission.CurrentGear",
            received_at_ms=1100,
            value=6,
            source="can0:1",
            sequence=2,
        ),
        Observation(
            name="Vehicle.Chassis.Brake.PedalPosition",
            received_at_ms=1000,
            value=0,
            source="can0:2",
            sequence=1,
        ),
        Observation(
            name="Vehicle.Chassis.Brake.PedalPosition",
            received_at_ms=1100,
            value=100,
            source="can0:2",
            sequence=2,
        ),
    ]
    decoded = decode_batch(dictionary, encode_batch(dictionary, obs))
    assert [o.value for o in decoded] == [-2, 6, 0, 100]

    with pytest.raises(TelemetryError, match="negative"):
        encode_batch(
            dictionary,
            [
                Observation(
                    name="Vehicle.Chassis.Brake.PedalPosition",
                    received_at_ms=1000,
                    value=-1,
                    source="can0:2",
                )
            ],
        )
    with pytest.raises(TelemetryError, match="sint64"):
        encode_batch(
            dictionary,
            [
                Observation(
                    name="Vehicle.Chassis.Brake.PedalPosition",
                    received_at_ms=1000,
                    value=(1 << 63),
                    source="can0:2",
                )
            ],
        )


def test_fail_closed_corrupt_containers_and_frames():
    with pytest.raises(TelemetryError, match="invalid VTS magic"):
        read_vts_bytes(b"BAD!")
    with pytest.raises(TelemetryError, match="truncated VTS frame header"):
        read_vts_bytes(VTS_MAGIC + b"\x00\x00\x01")
    with pytest.raises(TelemetryError, match="truncated VTS frame payload"):
        read_vts_bytes(VTS_MAGIC + struct.pack(">BI", FLAG_RAW, 10) + b"1234")
    with pytest.raises(TelemetryError, match="unsupported VTS frame flags"):
        read_vts_bytes(VTS_MAGIC + struct.pack(">BI", 0x99, 2) + b"\x00\x00")
    with pytest.raises(TelemetryError, match="corrupt zlib"):
        read_vts_bytes(VTS_MAGIC + struct.pack(">BI", FLAG_ZLIB, 4) + b"notz")

    # Zlib decompression bomb exceeds max_frame_bytes.
    bomb = zlib.compress(b"A" * 64 * 1024)
    tiny_limits = StreamLimits(max_frame_bytes=1024, allow_compression=True)
    with pytest.raises(TelemetryError, match="exceeds limit"):
        read_vts_bytes(
            VTS_MAGIC + struct.pack(">BI", FLAG_ZLIB, len(bomb)) + bomb, limits=tiny_limits
        )

    # Compressed frame rejected under EMBEDDED_LIMITS (allow_compression=False).
    d = Dictionary(
        vehicle_id="v",
        signals=(
            SignalSpec(id=1, name="Vehicle.Speed", value_kind=ValueKind.FLOAT, source="can0:1"),
        ),
    )
    vts_z = write_vts_bytes(d, [], compress=True)
    with pytest.raises(TelemetryError, match="rejected by active stream limits"):
        read_vts_bytes(vts_z, limits=EMBEDDED_LIMITS)

    # Corrupt ZIP & empty/malformed protobuf frames.
    with pytest.raises(TelemetryError, match="corrupt ZIP"):
        read_zip_bytes(b"PK\x03\x04not-a-valid-zip")
    with pytest.raises(TelemetryError, match="malformed protobuf"):
        decode_frame(b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff")
    with pytest.raises(TelemetryError, match="missing dictionary or batch body"):
        decode_frame(b"")


def test_fail_closed_hostile_protobuf_payloads():
    d = Dictionary(
        vehicle_id="v-hostile",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Speed",
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source="can0:1",
                quantization=Quantization(0, 1, -1),
                constraints=Constraints(min=0.0, max=200.0),
            ),
            SignalSpec(
                id=2,
                name="Vehicle.Powertrain.CombustionEngine.Speed",
                value_kind=ValueKind.FLOAT,
                source="can0:2",
            ),
        ),
    )

    # Unknown enum in Dictionary.
    bad_dict_pb = dictionary_to_pb(d)
    bad_dict_pb.signals[0].value_kind = telemetry_pb2.VALUE_KIND_UNSPECIFIED
    with pytest.raises(TelemetryError, match="ValueKind"):
        dictionary_from_pb(bad_dict_pb)

    def _base_batch() -> telemetry_pb2.Batch:
        b = telemetry_pb2.Batch(dictionary_fingerprint=d.fingerprint, base_received_ms=1000)
        s = b.series.add(
            signal_id=1,
            start_sequence=1,
            sample_count=3,
            first_received_delta_ms=0,
            first_interval_ms=10,
            received_dod_ms=[0],
            uniform_quality=telemetry_pb2.QUALITY_VALID,
        )
        s.quantized.first_step = 100
        s.quantized.step_deltas.extend([1, 1])
        return b

    # 1. Unknown quality enum.
    b = _base_batch()
    b.series[0].uniform_quality = telemetry_pb2.QUALITY_UNSPECIFIED
    with pytest.raises(TelemetryError, match="Quality"):
        decode_batch(d, b)

    # 2. Short presence bitset & dirty trailing padding bits.
    b = _base_batch()
    b.series[0].value_present_bits = b"\x07\x00"  # 2 bytes instead of 1 for 3 samples
    with pytest.raises(TelemetryError, match="bitset length mismatch"):
        decode_batch(d, b)

    b = _base_batch()
    b.series[0].value_present_bits = b"\x87"  # trailing bit 7 set for 3 samples
    with pytest.raises(TelemetryError, match="trailing padding bits"):
        decode_batch(d, b)

    # 3. Zero run length & OOM huge run length.
    b = _base_batch()
    b.series[0].quantized.run_lengths.extend([0, 2, 1])
    with pytest.raises(TelemetryError, match="run length must be positive"):
        decode_batch(d, b)

    b = _base_batch()
    b.series[0].quantized.ClearField("step_deltas")
    b.series[0].quantized.run_lengths.extend([2_000_000_000])
    with pytest.raises(TelemetryError, match="RLE length mismatch"):
        decode_batch(d, b)

    # 4. value_encoding mismatch (raw_doubles on a quantized signal).
    b = _base_batch()
    b.series[0].raw_doubles.values.extend([10.0, 10.1, 10.2])
    with pytest.raises(TelemetryError, match="expected quantized encoding"):
        decode_batch(d, b)

    # 5. Extra observed_offset_ms or present when has_observed_at is False.
    b = _base_batch()
    b.series[0].observed_offset_ms.append(-1)
    with pytest.raises(TelemetryError, match="has_observed_at is false"):
        decode_batch(d, b)

    b = _base_batch()
    b.series[0].has_observed_at = True
    b.series[0].observed_offset_ms.extend([-1, -1, -1, -1])
    with pytest.raises(TelemetryError, match="does not match present mask"):
        decode_batch(d, b)

    # 6. Backwards receipt timestamps.
    b = _base_batch()
    b.series[0].first_interval_ms = -5
    with pytest.raises(TelemetryError, match="non-decreasing"):
        decode_batch(d, b)

    # 7. Crafted batch violating constraints (speed 500.0 > max 200.0) rejected on decode.
    b = _base_batch()
    b.series[0].quantized.first_step = 5000  # 500.0 km/h
    with pytest.raises(TelemetryError, match="above max"):
        decode_batch(d, b)

    # 8. Non-finite NaN in RawDoubles rejected on decode.
    b_nan = telemetry_pb2.Batch(dictionary_fingerprint=d.fingerprint, base_received_ms=1000)
    s_nan = b_nan.series.add(
        signal_id=2,
        start_sequence=1,
        sample_count=1,
        uniform_quality=telemetry_pb2.QUALITY_VALID,
    )
    s_nan.raw_doubles.values.append(math.nan)
    with pytest.raises(TelemetryError, match="must be finite"):
        decode_batch(d, b_nan)


def test_embedded_raw_frame_limits():
    d = Dictionary(
        vehicle_id="car-42",
        profile_version="1.0.0",
        signals=(
            SignalSpec(
                id=1,
                name="Vehicle.Speed",
                unit="km/h",
                value_kind=ValueKind.FLOAT,
                source="can0:100",
                quantization=Quantization(0, 1, -1),
                constraints=Constraints(min=0.0, max=300.0),
            ),
        ),
    )

    dict_bytes = encode_dictionary_frame(d, limits=EMBEDDED_LIMITS)
    assert len(dict_bytes) <= EMBEDDED_LIMITS.max_frame_bytes
    parsed_dict = dictionary_from_pb(
        decode_frame(dict_bytes, limits=EMBEDDED_LIMITS).dictionary,
        limits=EMBEDDED_LIMITS,
    )
    assert parsed_dict == d

    with pytest.raises(TelemetryError, match="exceeds limit"):
        encode_dictionary_frame(d, limits=StreamLimits(max_frame_bytes=64))

    t0 = 1_764_151_200_000
    obs = [
        Observation(
            name="Vehicle.Speed",
            received_at_ms=t0 + i * 10,
            value=round(50.0 + (i % 20) * 0.1, 1),
            source="can0:100",
            sequence=i,
        )
        for i in range(10)
    ]
    batch = encode_batch(d, obs, limits=EMBEDDED_LIMITS)
    batch_bytes = encode_batch_frame(batch, limits=EMBEDDED_LIMITS)
    decoded = decode_batch(
        parsed_dict,
        decode_frame(batch_bytes, limits=EMBEDDED_LIMITS).batch,
        limits=EMBEDDED_LIMITS,
    )
    assert len(decoded) == 10

    with pytest.raises(TelemetryError, match="exceeds limit"):
        encode_batch(d, obs, limits=StreamLimits(max_samples_per_series=5))
