#!/usr/bin/env python3
"""Gesture teaching tool: record labelled gestures, build templates, classify.

Workflow:
  1. RECORD: capture a probe JSON where you perform gestures one at a time
     (static -> left rotate -> right rotate -> up shake -> down shake ...),
     then label each detected segment interactively. Saves gesture_templates.json.
  2. CLASSIFY: classify a new probe JSON against the templates (nearest
     template by normalized feature distance).

Segment features (per 200 ms window, then averaged per segment):
  accel_dev_rms, gyro_abs_mean, axis std shares (x/y/z), peak accel.

Usage:
    python gesture_teach.py record  gestures.json            # interactive labelling
    python gesture_teach.py classify gestures.json --templates gesture_templates.json
    python gesture_teach.py classify gestures.json --templates gesture_templates.json --json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import motion_gesture_probe as mgp  # reuse segmentation + features


def load_json_any(path: Path) -> Any:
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


def segment_features(segments: List[Dict[str, Any]]) -> List[Dict[str, float]]:
    """Per-segment feature vectors from motion_gesture_probe events."""
    # recompute raw window features is not stored; approximate from event stats
    features = []
    for event in segments:
        features.append({
            "accel_dev_rms": event.get("peak_accel_dev", 0.0) / 3.0,
            "gyro_abs_mean": event.get("mean_gyro_abs", 0.0),
            "duration_ms": float(event.get("duration_ms", 0.0)),
        })
    return features


def mean_std(values: List[float]) -> Dict[str, float]:
    n = len(values)
    if n == 0:
        return {"mean": 0.0, "std": 0.0}
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    return {"mean": mean, "std": math.sqrt(var)}


def build_templates(events: List[Dict[str, Any]], labels: List[str]) -> Dict[str, Any]:
    """Aggregate labelled segments into per-label templates."""
    by_label: Dict[str, List[Dict[str, float]]] = {}
    for event, label in zip(events, labels):
        by_label.setdefault(label, []).append(segment_features([event])[0])
    templates: Dict[str, Any] = {}
    for label, feats in by_label.items():
        templates[label] = {
            "count": len(feats),
            "accel_dev_rms": mean_std([f["accel_dev_rms"] for f in feats]),
            "gyro_abs_mean": mean_std([f["gyro_abs_mean"] for f in feats]),
            "duration_ms": mean_std([f["duration_ms"] for f in feats]),
        }
    return templates


def classify_event(event: Dict[str, Any], templates: Dict[str, Any]) -> tuple[str, float]:
    """Nearest-template classification with normalized distances."""
    feat = segment_features([event])[0]
    best_label, best_score = "unknown", float("inf")
    for label, tpl in templates.items():
        score = 0.0
        for key in ("accel_dev_rms", "gyro_abs_mean", "duration_ms"):
            mine = feat[key]
            ref = tpl[key]["mean"]
            ref_std = max(tpl[key]["std"], abs(ref) * 0.25 + 1e-6)
            score += ((mine - ref) / ref_std) ** 2
        if score < best_score:
            best_score, best_label = score, label
    return best_label, math.sqrt(best_score)


def cmd_record(args) -> int:
    input_path = Path(args.input)
    probe = load_json_any(input_path)
    if isinstance(probe, dict):
        probe = probe.get("data", {}).get("probe", probe.get("probe", probe))
    calibration = {}
    if args.calibration:
        calibration = load_json_any(Path(args.calibration))
    samples = mgp.load_samples(probe, calibration)
    if not samples:
        print("error: no samples found", file=sys.stderr)
        return 1
    events = mgp.recognize(samples, args.window_ms, args.hop_ms,
                           {"accel_gate": args.static_accel_gate,
                            "gyro_gate": args.static_gyro_gate})
    if not events:
        print("error: no segments detected (try a longer capture)", file=sys.stderr)
        return 1
    print(f"found {len(events)} segments; label each one:")
    print("  [1] static   [2] left-rotate   [3] right-rotate")
    print("  [4] up-shake   [5] down-shake   [6] skip")
    labels: List[str] = []
    label_names = {1: "static", 2: "left_rotate", 3: "right_rotate",
                   4: "up_shake", 5: "down_shake"}
    for i, event in enumerate(events, 1):
        start = event["start_ms"] / 1000.0
        end = event["end_ms"] / 1000.0
        print(f"[{i}] {start:.2f}-{end:.2f}s peak={event['peak_accel_dev']:.2f} gyro={event['mean_gyro_abs']:.2f}")
        while True:
            try:
                choice = input("  label (1-6): ").strip()
                n = int(choice)
                if n in label_names:
                    labels.append(label_names[n])
                    break
                if n == 6:
                    labels.append(None)
                    break
            except ValueError:
                pass
            print("  invalid, enter 1-6")
    pairs = [(e, l) for e, l in zip(events, labels) if l]
    if not pairs:
        print("error: nothing labelled", file=sys.stderr)
        return 1
    templates = build_templates([e for e, _ in pairs], [l for _, l in pairs])
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "gesture-templates.v1",
        "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "templates": templates,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    counts = ", ".join(f"{k}={v['count']}" for k, v in templates.items())
    print(f"templates saved to {out} ({counts})")
    return 0


def cmd_classify(args) -> int:
    templates_path = Path(args.templates)
    if not templates_path.exists():
        print(f"error: templates not found: {templates_path} (run 'record' first)", file=sys.stderr)
        return 1
    payload = load_json_any(templates_path)
    templates = payload.get("templates", payload)
    input_path = Path(args.input)
    probe = load_json_any(input_path)
    if isinstance(probe, dict):
        probe = probe.get("data", {}).get("probe", probe.get("probe", probe))
    calibration = {}
    if args.calibration:
        calibration = load_json_any(Path(args.calibration))
    samples = mgp.load_samples(probe, calibration)
    if not samples:
        print("error: no samples found", file=sys.stderr)
        return 1
    events = mgp.recognize(samples, args.window_ms, args.hop_ms,
                           {"accel_gate": args.static_accel_gate,
                            "gyro_gate": args.static_gyro_gate})
    results = []
    for event in events:
        label, score = classify_event(event, templates)
        results.append({**event, "gesture": label, "distance": round(score, 3)})
        start = event["start_ms"] / 1000.0
        end = event["end_ms"] / 1000.0
        print(f"[{start:7.2f}-{end:7.2f}s] {label:<14} dist={score:.2f} "
              f"peak={event['peak_accel_dev']:.2f} gyro={event['mean_gyro_abs']:.2f}")
    if args.json:
        print(json.dumps({"events": results}, ensure_ascii=False, indent=2))
    if args.output:
        Path(args.output).write_text(
            json.dumps({"events": results}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"events written to {args.output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, func in (("record", cmd_record), ("classify", cmd_classify)):
        p = sub.add_parser(name)
        p.add_argument("input", help="SportXms probe JSON")
        p.add_argument("--calibration", default="")
        p.add_argument("--window-ms", type=int, default=200)
        p.add_argument("--hop-ms", type=int, default=100)
        p.add_argument("--static-accel-gate", type=float, default=0.35)
        p.add_argument("--static-gyro-gate", type=float, default=0.05)
        if name == "record":
            p.add_argument("-o", "--output", default="gesture_templates.json")
        else:
            p.add_argument("--templates", required=True)
            p.add_argument("--json", action="store_true")
            p.add_argument("-o", "--output", default="")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "record":
        return cmd_record(args)
    return cmd_classify(args)


if __name__ == "__main__":
    raise SystemExit(main())
