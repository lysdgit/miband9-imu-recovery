#!/usr/bin/env python3
"""Gesture teaching tool: add gestures one at a time, then classify.

Workflow:
  teach:  menu-driven. Pick a gesture (static / left-rotate / right-rotate /
          up-shake / down-shake) -> live-capture 3 s of that gesture ->
          features extracted and appended to gesture_templates.json ->
          back to the menu for the next gesture.
  classify: classify segments of a new capture against the templates.

Usage:
    python gesture_teach.py teach                       # interactive, one gesture at a time
    python gesture_teach.py teach --capture-ms 4000    # longer captures
    python gesture_teach.py classify capture.json --templates gesture_templates.json
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import motion_gesture_probe as mgp  # reuse segmentation + features

HERE = Path(__file__).resolve().parent
TEMPLATES_DEFAULT = HERE / "gesture_templates.json"

GESTURES = {
    "1": ("static", "keep the band still"),
    "2": ("left_rotate", "rotate the wrist left (counter-clockwise viewed from above)"),
    "3": ("right_rotate", "rotate the wrist right (clockwise viewed from above)"),
    "4": ("up_shake", "shake the wrist up"),
    "5": ("down_shake", "shake the wrist down"),
}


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


def save_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# capture + features
# ---------------------------------------------------------------------------

def capture_probe(capture_ms: int, calibration: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Run one live SportXms capture via the miband9ctl CLI; return the probe dict."""
    cmd = [sys.executable, "-m", "miband9ctl", "band", "sport-xms-probe",
           "--start", "--capture-ms", str(capture_ms), "--json"]
    proc = subprocess.run(cmd, cwd=HERE, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"capture failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            probe = json.loads(line)
            if calibration and probe.get("data", {}).get("probe", {}).get("packets"):
                pass  # calibration applied below via load_samples
            return probe
    raise RuntimeError("no JSON in capture output")


def probe_features(probe: Dict[str, Any], calibration: Dict[str, Any]) -> List[Dict[str, float]]:
    """Segment a probe capture and return per-segment feature dicts."""
    samples = mgp.load_samples(probe, calibration)
    if not samples:
        return []
    events = mgp.recognize(samples, 200, 100,
                          {"accel_gate": calibration.get("_accel_gate", 0.35),
                           "gyro_gate": calibration.get("_gyro_gate", 0.05)})
    features = []
    for event in events:
        features.append({
            "accel_dev_rms": event.get("peak_accel_dev", 0.0) / 3.0,
            "gyro_abs_mean": float(event.get("mean_gyro_abs", 0.0)),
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


# ---------------------------------------------------------------------------
# templates file (raw samples per label, aggregated on read)
# ---------------------------------------------------------------------------

def load_templates(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"schema": "gesture-templates.v2", "created_at": None,
                "samples": {}}
    data = load_json_any(path)
    if "samples" not in data:
        # migrate v1 (aggregated) to v2 (raw samples) as empty
        data["samples"] = {}
    return data


def aggregate(data: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate raw samples into per-label mean/std templates."""
    templates: Dict[str, Any] = {}
    for label, feats in (data.get("samples") or {}).items():
        if not feats:
            continue
        templates[label] = {
            "count": len(feats),
            "accel_dev_rms": mean_std([f["accel_dev_rms"] for f in feats]),
            "gyro_abs_mean": mean_std([f["gyro_abs_mean"] for f in feats]),
            "duration_ms": mean_std([f["duration_ms"] for f in feats]),
        }
    return templates


def classify_event(event: Dict[str, Any], templates: Dict[str, Any]) -> tuple[str, float]:
    feat = {
        "accel_dev_rms": event.get("peak_accel_dev", 0.0) / 3.0,
        "gyro_abs_mean": float(event.get("mean_gyro_abs", 0.0)),
        "duration_ms": float(event.get("duration_ms", 0.0)),
    }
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


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_teach(args) -> int:
    data = load_templates(Path(args.templates))
    samples_by_label: Dict[str, List[Dict[str, float]]] = data.setdefault("samples", {})
    print("gesture teaching — add one gesture at a time")
    print("  [1] static   [2] left-rotate   [3] right-rotate")
    print("  [4] up-shake  [5] down-shake   [0] finish & save")
    while True:
        choice = input("\ngesture to add (0-5): ").strip()
        if choice == "0":
            break
        if choice not in GESTURES:
            print("invalid, enter 0-5")
            continue
        label, instruction = GESTURES[choice]
        print(f"\n>>> next {args.capture_ms // 1000}s: {instruction}")
        input("    press Enter to start the capture…")
        try:
            probe = capture_probe(args.capture_ms)
        except RuntimeError as exc:
            print(f"    capture failed: {exc}")
            continue
        feats = probe_features(probe, {})
        if not feats:
            print("    no segments detected — try a bigger motion")
            continue
        samples_by_label.setdefault(label, []).extend(feats)
        n = len(samples_by_label[label])
        print(f"    added {len(feats)} segment(s) to '{label}' (total {n})")
    data["created_at"] = datetime.now(timezone.utc).isoformat()
    save_json(Path(args.templates), data)
    counts = ", ".join(f"{k}={len(v)}" for k, v in samples_by_label.items())
    print(f"\nsaved {args.templates} ({counts})")
    return 0


def cmd_classify(args) -> int:
    templates_path = Path(args.templates)
    if not templates_path.exists():
        print(f"error: templates not found: {templates_path} (run 'teach' first)", file=sys.stderr)
        return 1
    data = load_templates(templates_path)
    templates = aggregate(data)
    if not templates:
        print("error: templates file is empty (run 'teach' first)", file=sys.stderr)
        return 1
    probe = load_json_any(Path(args.input))
    if isinstance(probe, dict):
        probe = probe.get("data", {}).get("probe", probe.get("probe", probe))
    samples = mgp.load_samples(probe, {})
    if not samples:
        print("error: no samples found", file=sys.stderr)
        return 1
    events = mgp.recognize(samples, 200, 100, {"accel_gate": 0.35, "gyro_gate": 0.05})
    results = []
    for event in events:
        label, score = classify_event(event, templates)
        results.append({**event, "gesture": label, "distance": round(score, 3)})
        start = event["start_ms"] / 1000.0
        end = event["end_ms"] / 1000.0
        print(f"[{start:7.2f}-{end:7.2f}s] {label:<14} dist={score:.2f} "
              f"peak={event['peak_accel_dev']:.2f} gyro={event['mean_gyro_abs']:.2f}")
    if args.json:
        print(json.dumps({"events": results, "templates": templates}, ensure_ascii=False, indent=2))
    if args.output:
        save_json(Path(args.output), {"events": results})
        print(f"events written to {args.output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    teach = sub.add_parser("teach", help="add gestures one at a time")
    teach.add_argument("--templates", default=str(TEMPLATES_DEFAULT))
    teach.add_argument("--capture-ms", type=int, default=3000)
    classify = sub.add_parser("classify", help="classify a capture against templates")
    classify.add_argument("input", help="SportXms probe JSON")
    classify.add_argument("--templates", default=str(TEMPLATES_DEFAULT))
    classify.add_argument("--json", action="store_true")
    classify.add_argument("-o", "--output", default="")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "teach":
        return cmd_teach(args)
    return cmd_classify(args)


if __name__ == "__main__":
    raise SystemExit(main())
