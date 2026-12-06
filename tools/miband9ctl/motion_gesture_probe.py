#!/usr/bin/env python3
"""Segment-level motion gesture recognition for Mi Band 9 SportXms IMU.

Classifies a captured probe stream into segments:
    static -> lift -> flick_left/right -> fast rotation

Approach (classical, no ML):
  1. Rebuild per-sample rows (accel + gyro, 100 Hz) from probe packet CSVs.
  2. Apply static calibration: subtract gyro bias and accel neutral vector.
  3. Slide fixed windows (default 200 ms, 100 ms hop) and compute features:
     accel deviation RMS, peak deviation, mean |gyro|, dominant axis.
  4. Label each window, then merge consecutive equal labels into segments.

Usage:
    python -m miband9ctl band sport-xms-probe --start --capture-ms 25000 --json > gestures.json
    python motion_gesture_probe.py gestures.json --calibration calibration.json
    python motion_gesture_probe.py gestures.json --json -o events.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_WINDOW_MS = 200
DEFAULT_HOP_MS = 100

# Static gates (from calibration vibration_gate when available, else defaults).
STATIC_ACCEL_GATE = 0.35   # m/s^2 RMS deviation from neutral while "static"
STATIC_GYRO_GATE = 0.05    # rad/s mean |gyro| while "static"

# Event thresholds (absolute; tune per wrist/owner).
FLICK_ACCEL_THR = 2.0      # m/s^2 peak accel deviation => flick impulse
LIFT_ACCEL_THR = 1.2       # m/s^2 sustained RMS deviation => lift
LIFT_Z_DOMINANCE = 0.6     # |z| std share required for lift
ROT_GYRO_THR = 0.8         # rad/s sustained mean |gyro| => fast rotation

MIN_SEGMENT_MS = 120       # shorter segments are merged into neighbours
FLICK_MIN_MS = 120         # flicks are short; keep at least one window


def load_json_any(path: Path) -> Any:
    """Read probe/calibration JSON written by PowerShell redirection (UTF-16),
    plain UTF-8 (with or without BOM), or cp936."""
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig")
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")
    return json.loads(text)


def csv_floats(value: Any) -> List[float]:
    return [float(part) for part in str(value or "").split(",") if part.strip()]


def load_samples(probe: Dict[str, Any], calibration: Dict[str, Any]) -> List[Dict[str, float]]:
    """Flatten probe packets into per-sample rows with calibration applied."""
    neutral = calibration.get("accel_neutral") or {"x": 0.0, "y": 0.0, "z": 9.81}
    bias = calibration.get("gyro_bias") or {"x": 0.0, "y": 0.0, "z": 0.0}
    packets = (probe.get("packets") or [])
    samples: List[Dict[str, float]] = []
    for packet in packets:
        t_values = csv_floats(packet.get("accel_t_values"))
        ax = csv_floats(packet.get("accel_x_values"))
        ay = csv_floats(packet.get("accel_y_values"))
        az = csv_floats(packet.get("accel_z_values"))
        gx = csv_floats(packet.get("gyro_x_values"))
        gy = csv_floats(packet.get("gyro_y_values"))
        gz = csv_floats(packet.get("gyro_z_values"))
        for i in range(len(t_values)):
            samples.append({
                "t_ms": t_values[i] / 1e3,  # Mi firmware timestamps are microseconds
                "ax": ax[i] - float(neutral.get("x", 0.0)),
                "ay": ay[i] - float(neutral.get("y", 0.0)),
                "az": az[i] - float(neutral.get("z", 9.81)),
                "gx": gx[i] - float(bias.get("x", 0.0)),
                "gy": gy[i] - float(bias.get("y", 0.0)),
                "gz": gz[i] - float(bias.get("z", 0.0)),
            })
    return samples


def std(values: List[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def window_features(samples: List[Dict[str, float]]) -> Dict[str, float]:
    n = len(samples)
    dev_sq = sum(s["ax"] ** 2 + s["ay"] ** 2 + s["az"] ** 2 for s in samples)
    accel_dev_rms = math.sqrt(dev_sq / n) if n else 0.0
    gyro_abs_mean = sum(math.sqrt(s["gx"] ** 2 + s["gy"] ** 2 + s["gz"] ** 2) for s in samples) / n if n else 0.0
    accel_peak = max((math.sqrt(s["ax"] ** 2 + s["ay"] ** 2 + s["az"] ** 2) for s in samples), default=0.0)
    stds = {
        "x": std([s["ax"] for s in samples]),
        "y": std([s["ay"] for s in samples]),
        "z": std([s["az"] for s in samples]),
    }
    dominant_axis = max(stds, key=lambda axis: stds[axis])
    axis_mean = sum(s[{"x": "ax", "y": "ay", "z": "az"}[dominant_axis]] for s in samples) / n if n else 0.0
    z_share = stds["z"] / (stds["x"] + stds["y"] + stds["z"] + 1e-9)
    return {
        "n": n,
        "accel_dev_rms": accel_dev_rms,
        "gyro_abs_mean": gyro_abs_mean,
        "accel_peak": accel_peak,
        "dominant_axis": dominant_axis,
        "axis_mean": axis_mean,
        "z_share": z_share,
    }


def classify_window(features: Dict[str, float], gates: Dict[str, float]) -> str:
    if features["accel_dev_rms"] < gates["accel_gate"] and features["gyro_abs_mean"] < gates["gyro_gate"]:
        return "static"
    if features["gyro_abs_mean"] >= ROT_GYRO_THR:
        return "rotation_" + features["dominant_axis"]
    if features["accel_peak"] >= FLICK_ACCEL_THR:
        axis = features["dominant_axis"]
        direction = "right" if features["axis_mean"] >= 0 else "left"
        if axis == "x":
            return "flick_" + direction
        if axis == "y":
            return "flick_up" if features["axis_mean"] >= 0 else "flick_down"
        return "flick_forward" if features["axis_mean"] >= 0 else "flick_back"
    if features["accel_dev_rms"] >= LIFT_ACCEL_THR and features["z_share"] >= LIFT_Z_DOMINANCE:
        return "lift"
    if features["accel_dev_rms"] >= LIFT_ACCEL_THR:
        return "motion"
    return "static"


def recognize(samples: List[Dict[str, float]], window_ms: int, hop_ms: int,
              gates: Dict[str, float]) -> List[Dict[str, Any]]:
    if not samples:
        return []
    t_min = samples[0]["t_ms"]
    t_max = samples[-1]["t_ms"]

    # Window pass: label every window, then smooth labels with a 3-window
    # majority vote to suppress single-window flick/rotation boundary jitter.
    labels: List[str] = []
    windows: List[Dict[str, float]] = []
    t = t_min
    while t + window_ms <= t_max + 1e-6:
        window = [s for s in samples if t <= s["t_ms"] < t + window_ms]
        if not window:
            t += hop_ms
            continue
        features = window_features(window)
        labels.append(classify_window(features, gates))
        windows.append(features)
        t += hop_ms
    if labels and len(labels) >= 3:
        smoothed: List[str] = []
        for i in range(len(labels)):
            neighbours = [labels[max(0, i - 1)], labels[i], labels[min(len(labels) - 1, i + 1)]]
            order = sorted(set(neighbours), key=neighbours.count, reverse=True)
            smoothed.append(order[0])
        labels = smoothed

    events: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for i, label in enumerate(labels):
        window = windows[i]
        start = t_min + i * hop_ms
        end = start + window_ms
        if current is not None and current["label"] == label:
            current["end_ms"] = end
            current["peak_accel"] = max(current["peak_accel"], window["accel_peak"])
            current["mean_gyro"] = max(current["mean_gyro"], window["gyro_abs_mean"])
        else:
            if current is not None:
                events.append(current)
            current = {
                "label": label,
                "start_ms": start,
                "end_ms": end,
                "peak_accel": window["accel_peak"],
                "mean_gyro": window["gyro_abs_mean"],
            }
    if current is not None:
        events.append(current)

    merged: List[Dict[str, Any]] = []
    for event in events:
        duration = event["end_ms"] - event["start_ms"]
        too_short = duration < MIN_SEGMENT_MS and not event["label"].startswith("flick")
        if too_short and merged:
            previous = merged[-1]
            previous["end_ms"] = event["end_ms"] - t_min
            previous["peak_accel"] = max(previous["peak_accel"], event["peak_accel"])
            previous["mean_gyro"] = max(previous["mean_gyro"], event["mean_gyro"])
            continue
        if too_short:
            continue
        merged.append({
            "label": event["label"],
            "start_ms": event["start_ms"] - t_min,
            "end_ms": event["end_ms"] - t_min,
            "duration_ms": event["end_ms"] - event["start_ms"],
            "peak_accel_dev": round(event["peak_accel"], 3),
            "mean_gyro_abs": round(event["mean_gyro"], 3),
        })
    return merged


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", help="miband9ctl SportXms probe JSON file")
    parser.add_argument("--calibration", default="", help="calibration JSON from imu_static_calibration.py")
    parser.add_argument("--window-ms", type=int, default=DEFAULT_WINDOW_MS)
    parser.add_argument("--hop-ms", type=int, default=DEFAULT_HOP_MS)
    parser.add_argument("--static-accel-gate", type=float, default=STATIC_ACCEL_GATE)
    parser.add_argument("--static-gyro-gate", type=float, default=STATIC_GYRO_GATE)
    parser.add_argument("--flick-thr", type=float, default=FLICK_ACCEL_THR)
    parser.add_argument("--rot-thr", type=float, default=ROT_GYRO_THR)
    parser.add_argument("-o", "--output", default="", help="optional events JSON output path")
    parser.add_argument("--json", action="store_true", help="print machine-readable events JSON")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    global FLICK_ACCEL_THR, ROT_GYRO_THR
    FLICK_ACCEL_THR = args.flick_thr
    ROT_GYRO_THR = args.rot_thr

    input_path = Path(args.input)
    probe = load_json_any(input_path)
    if isinstance(probe, dict):
        probe = probe.get("data", {}).get("probe", probe.get("probe", probe))
    calibration: Dict[str, Any] = {}
    if args.calibration:
        calibration = load_json_any(Path(args.calibration))
        gates = {
            "accel_gate": calibration.get("vibration_gate", {}).get("accel_delta_threshold", args.static_accel_gate),
            "gyro_gate": calibration.get("vibration_gate", {}).get("gyro_abs_threshold", args.static_gyro_gate),
        }
    else:
        gates = {"accel_gate": args.static_accel_gate, "gyro_gate": args.static_gyro_gate}

    samples = load_samples(probe, calibration)
    if not samples:
        print("error: no samples found in probe JSON", file=sys.stderr)
        return 1
    events = recognize(samples, args.window_ms, args.hop_ms, gates)

    if args.json:
        print(json.dumps({"sample_count": len(samples), "events": events}, ensure_ascii=False, indent=2))
    else:
        print(f"samples: {len(samples)}  events: {len(events)}")
        for event in events:
            start = event["start_ms"] / 1000.0
            end = event["end_ms"] / 1000.0
            print(f"[{start:7.2f}-{end:7.2f}s] {event['label']:<14} peak_accel={event['peak_accel_dev']:6.2f} m/s2  mean_gyro={event['mean_gyro_abs']:5.2f} rad/s")

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps({"sample_count": len(samples), "events": events}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"events written to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
