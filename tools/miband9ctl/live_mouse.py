#!/usr/bin/env python3
"""Mi Band 9 as a wireless air mouse (movement only, no clicks).

Streams the SportXms IMU, locks gyro bias on a quiet startup window, then
integrates wrist rotation into relative cursor deltas:

    horizontal cursor = gyro yaw  (rotation around gravity axis)
    vertical cursor   = gyro pitch (wrist tilt up/down)

Movements only: the cursor is moved with user32.SetCursorPos, which never
generates click events.

Controls:
    hold Right Ctrl  -> recenter (zero accumulated rotation offset)
    press Esc        -> quit

Usage:
    python live_mouse.py                       # live air mouse
    python live_mouse.py --dry-run            # print deltas, move nothing
    python live_mouse.py --calibration calibration.json --sensitivity 500
"""
from __future__ import annotations

import argparse
import ctypes
import math
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_sportxms_web import (  # reuse the proven stream machinery
    DEFAULT_PACKAGE,
    SharedState,
    broadcast_probe,
    build_samples,
    clear_logcat,
    extract_payload,
    start_logcat,
)

QUIET_GATE = 0.15       # rad/s gyro RMS to accept the startup calibration window
CALIB_WINDOW = 100      # samples for bias lock (1 s @100Hz)
CALIB_MIN_SAMPLES = 150
CALIB_TIMEOUT_S = 8.0    # give up on perfect stillness after this, use best window
FRAME_MS = 20           # cursor update interval
MAX_SPEED_PX = 1500     # px/s clamp (prevents jumps)
MIN_SENS = 200.0       # px/rad base sensitivity
ACCEL_EXP = 1.6        # exponent for speed-proportional amplification


class User32(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def get_cursor_pos() -> tuple[int, int]:
    pt = User32()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.left), int(pt.top)


def set_cursor_pos(x: int, y: int) -> None:
    ctypes.windll.user32.SetCursorPos(int(x), int(y))


def vk_down(vk: int) -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


class AirMouse:
    """Gyro-bias-locked relative rotation -> cursor deltas."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.buf: list[list[float]] = []
        self.inited = False
        self.bias = np.zeros(3)
        self.yaw = 0.0
        self.pitch = 0.0
        self.t_prev: Optional[float] = None
        self.samples: list[dict[str, Any]] = []
        self.calib_start: Optional[float] = None
        self.status = "CALIBRATING — keep the band still…"

    def add_samples(self, samples: list[dict[str, Any]]) -> None:
        self.samples.extend(samples)
        if not self.inited:
            for s in samples:
                self.buf.append([s.get("t", 0.0), s["gx"], s["gy"], s["gz"]])
                if len(self.buf) > CALIB_MIN_SAMPLES + CALIB_WINDOW:
                    self.buf = self.buf[-CALIB_MIN_SAMPLES:]
            if self.calib_start is None:
                self.calib_start = time.monotonic()
            waited = time.monotonic() - self.calib_start
            self._try_calibrate(force=waited > CALIB_TIMEOUT_S)
            return
        self.samples = samples[-8:]

    def _try_calibrate(self, force: bool = False) -> None:
        if len(self.buf) < CALIB_MIN_SAMPLES:
            return
        best_score, best_start = float("inf"), 0
        for start in range(0, len(self.buf) - CALIB_WINDOW + 1, 25):
            window = self.buf[start:start + CALIB_WINDOW]
            score = sum(math.sqrt(w[1] ** 2 + w[2] ** 2 + w[3] ** 2) for w in window) / len(window)
            if score < best_score:
                best_score, best_start = score, start
        if best_score > QUIET_GATE and not force:
            self.status = (f"CALIBRATING — still moving (best {best_score:.3f} rad/s, "
                          f"need < {QUIET_GATE})…")
            return
        window = self.buf[best_start:best_start + CALIB_WINDOW]
        self.bias = np.array([sum(w[1] for w in window) / len(window),
                             sum(w[2] for w in window) / len(window),
                             sum(w[3] for w in window) / len(window)])
        self.inited = True
        if force:
            self.status = ("air mouse active (bias locked from best window, still noisy) — "
                          "rotate wrist to move cursor (Right Ctrl = recenter, Esc = quit)")
        else:
            self.status = "air mouse active — rotate wrist to move cursor (Right Ctrl = recenter, Esc = quit)"

    def frame(self) -> tuple[float, float]:
        """Consume queued samples; return (dx_px, dy_px) for this frame."""
        if not self.inited or not self.samples:
            return 0.0, 0.0
        dt = FRAME_MS / 1000.0
        dx = dy = 0.0
        for s in self.samples:
            raw_y = s["gy"] - self.bias[1]  # pitch -> vertical cursor
            raw_z = s["gz"] - self.bias[2]  # yaw -> horizontal cursor
            if self.t_prev is not None and s.get("t") is not None:
                dt = max(1.0, min(50.0, (s["t"] - self.t_prev) / 1000.0)) / 1000.0
            dead = self.args.deadzone
            if abs(raw_z) > dead:
                self.yaw += raw_z * dt
            if abs(raw_y) > dead:
                self.pitch += raw_y * dt
            self.t_prev = s.get("t")
        # mild acceleration: bigger rotations move proportionally faster
        dx = self.yaw * self.args.sensitivity * (1.0 + 2.0 * abs(self.yaw))
        dy = self.pitch * self.args.sensitivity * (1.0 + 2.0 * abs(self.pitch))
        if self.args.invert_x:
            dx = -dx
        if self.args.invert_y:
            dy = -dy
        self.yaw = 0.0
        self.pitch = 0.0
        self.samples = []
        return dx, dy


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial")
    parser.add_argument("--package", default=DEFAULT_PACKAGE)
    parser.add_argument("--duration-ms", type=int, default=600000)
    parser.add_argument("--sport-type", type=int, default=812)
    parser.add_argument("--did", default="")
    parser.add_argument("--start", dest="start", action="store_true", default=True)
    parser.add_argument("--no-start", dest="start", action="store_false")
    parser.add_argument("--adb-timeout", type=int, default=30)
    parser.add_argument("--sensitivity", type=float, default=600.0,
                        help="pixels per radian of wrist rotation (before acceleration)")
    parser.add_argument("--deadzone", type=float, default=0.03,
                        help="rad/s below which rotation is ignored")
    parser.add_argument("--invert-x", action="store_true")
    parser.add_argument("--invert-y", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="print deltas without moving the cursor")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.duration_ms = max(500, min(args.duration_ms, 600000))

    request_id = uuid.uuid4().hex[:12]
    nonce = uuid.uuid4().hex
    state = SharedState(request_id=request_id, nonce=nonce, duration_ms=args.duration_ms,
                       raw_log=f"artifacts/sport_xms_probe/live_mouse_{time.strftime('%Y%m%d_%H%M%S')}.log")
    clear_logcat(args.serial)
    logcat = start_logcat(args.serial)

    packets: list[dict[str, Any]] = []
    lock = threading.Lock()

    def reader() -> None:
        assert logcat.stdout is not None
        for line in logcat.stdout:
            payload = extract_payload(line, nonce)
            if payload is not None:
                with lock:
                    packets.append(payload)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    sent = broadcast_probe(args, request_id, nonce)
    if sent.returncode != 0:
        print(f"broadcast failed: {(sent.stderr or sent.stdout).strip()}", file=sys.stderr)
        logcat.terminate()
        return 1

    mouse = AirMouse(args)
    print("Phase 1: keep the band still until 'air mouse active'", flush=True)
    cx, cy = get_cursor_pos()
    print(f"cursor starts at ({cx}, {cy}); sensitivity {args.sensitivity} px/rad, "
          f"deadzone {args.deadzone} rad/s", flush=True)

    try:
        last_status = None
        last_print = time.monotonic()
        while not state.complete:
            with lock:
                new = packets[:]
                packets.clear()
            if new:
                mouse.add_samples(build_samples(new[0]))
                for payload in new[1:]:
                    mouse.add_samples(build_samples(payload))
            if mouse.status != last_status:
                print(mouse.status, flush=True)
                last_status = mouse.status
            elif time.monotonic() - last_print > 3.0:
                print(f"… {mouse.status.split('—')[0].strip()}", flush=True)
                last_print = time.monotonic()
            if vk_down(0x1B):  # Esc
                print("quit")
                break
            if vk_down(0xA3):  # Right Ctrl held -> recenter
                mouse.yaw = 0.0
                mouse.pitch = 0.0
                cx, cy = get_cursor_pos()
                print(f"recentered at ({cx}, {cy})", flush=True)
                time.sleep(0.15)
                continue
            dx, dy = mouse.frame()
            if mouse.status.startswith("air mouse") and (dx or dy):
                speed = math.hypot(dx, dy) / (FRAME_MS / 1000.0)
                if speed > MAX_SPEED_PX:
                    scale = MAX_SPEED_PX / speed
                    dx *= scale
                    dy *= scale
                if not args.dry_run:
                    set_cursor_pos(cx + dx, cy + dy)
                    cx += dx
                    cy += dy
                else:
                    print(f"delta ({dx:+7.1f}, {dy:+7.1f}) px  ->  ({cx + dx:.0f}, {cy + dy:.0f})")
            time.sleep(FRAME_MS / 1000.0)
    except KeyboardInterrupt:
        pass
    finally:
        logcat.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
