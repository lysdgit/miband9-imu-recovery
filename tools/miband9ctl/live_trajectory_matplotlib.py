#!/usr/bin/env python3
"""Live trajectory window (matplotlib) for Mi Band 9 SportXms IMU.

Two-phase design:
  1. CALIBRATION: keep the band still. The tool waits for a quiet window
     (>= 1 s with low gyro magnitude), locks gyro bias + initial attitude
     from it, and only then starts integrating.
  2. INTEGRATION: attitude (gravity vector + relative yaw) -> linear accel in
     world frame -> trapezoidal velocity -> trapezoidal position, drawn live.

Usage:
    python live_trajectory_matplotlib.py                 # interactive window
    python live_trajectory_matplotlib.py --save-png out.png --duration-ms 15000
"""
from __future__ import annotations

import argparse
import math
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import numpy as np

import matplotlib

try:
    matplotlib.use("TkAgg")  # interactive window
except Exception:
    pass  # headless fallback keeps Agg

import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation

# trajectory_display.py lives one directory up (tools/)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from live_sportxms_web import (  # reuse the proven stream machinery
    DEFAULT_PACKAGE,
    SharedState,
    broadcast_probe,
    build_samples,
    clear_logcat,
    extract_payload,
    start_logcat,
)
from trajectory_display import euler_to_quat, quat_multiply, quat_normalize, quat_to_rotmat

CALIB_WINDOW = 100      # samples used for bias/attitude lock (1 s @100Hz)
CALIB_MIN_SAMPLES = 150  # wait for at least 1.5 s before judging quietness
QUIET_GATE = 0.08       # rad/s mean gyro magnitude to accept a calibration window
GRAVITY = 9.81
MAX_BUFFER = 12000


class LiveIntegrator:
    """Calibration phase -> locked-bias incremental integration."""

    def __init__(self) -> None:
        self.buf: list[list[float]] = []
        self.inited = False
        self.bias = np.zeros(3)
        self.q0 = np.array([1.0, 0.0, 0.0, 0.0])
        self.q = self.q0.copy()
        self.P = np.zeros((1, 3))
        self.V = np.zeros((1, 3))
        self.A = np.zeros((1, 3))
        self.Q = [self.q0.copy()]
        self.t_prev: Optional[float] = None
        self.status = "CALIBRATING — keep the band still…"
        self.best_gyro_rms = float("inf")

    def add_samples(self, samples: list[dict[str, Any]]) -> None:
        for s in samples:
            row = [s.get("t", 0.0), s["ax"], s["ay"], s["az"], s["gx"], s["gy"], s["gz"]]
            if not self.inited:
                self.buf.append(row)
                if len(self.buf) > CALIB_MIN_SAMPLES + CALIB_WINDOW:
                    self.buf = self.buf[-CALIB_MIN_SAMPLES:]
                self._try_calibrate()
                continue
            self._integrate(row)

    def _try_calibrate(self) -> None:
        if len(self.buf) < CALIB_MIN_SAMPLES:
            return
        best_score, best_start = float("inf"), 0
        for start in range(0, len(self.buf) - CALIB_WINDOW + 1, 25):
            window = self.buf[start:start + CALIB_WINDOW]
            score = sum(
                math.sqrt(w[4] ** 2 + w[5] ** 2 + w[6] ** 2) for w in window
            ) / len(window)
            if score < best_score:
                best_score, best_start = score, start
        self.best_gyro_rms = best_score
        if best_score > QUIET_GATE:
            self.status = (f"CALIBRATING — still moving (best window gyro RMS "
                          f"{best_score:.3f} rad/s, need < {QUIET_GATE})…")
            return
        window = self.buf[best_start:best_start + CALIB_WINDOW]
        ax = sum(w[1] for w in window) / len(window)
        ay = sum(w[2] for w in window) / len(window)
        az = sum(w[3] for w in window) / len(window)
        gx = sum(w[4] for w in window) / len(window)
        gy = sum(w[5] for w in window) / len(window)
        gz = sum(w[6] for w in window) / len(window)
        self.bias = np.array([gx, gy, gz])
        pitch = -math.atan2(ax, math.sqrt(ay * ay + az * az))
        roll = math.atan2(ay, az)
        self.q0 = euler_to_quat(0.0, pitch, roll)
        self.q = self.q0.copy()
        self.inited = True
        self.status = "integrating…"

    def _integrate(self, row: list[float]) -> None:
        t, ax, ay, az, gx, gy, gz = row
        gx -= self.bias[0]
        gy -= self.bias[1]
        gz -= self.bias[2]
        dt = 10.0 / 1000.0
        if self.t_prev is not None and t is not None:
            dt = max(1.0, min(50.0, (t - self.t_prev) / 1000.0)) / 1000.0
        a_body = np.array([ax, ay, az])
        w = np.array([gx, gy, gz])
        w_last = self._w_last if hasattr(self, "_w_last") else w
        R = quat_to_rotmat(self.q)
        a_world = R @ a_body - np.array([0.0, 0.0, GRAVITY])
        v = self.V[-1] + 0.5 * (a_world + self.A[-1]) * dt
        p = self.P[-1] + 0.5 * (self.V[-1] + v) * dt
        self.A = np.vstack([self.A, a_world])
        self.V = np.vstack([self.V, v])
        self.P = np.vstack([self.P, p])
        w_avg = 0.5 * (w + w_last)
        omega = np.array([0.0, w_avg[0], w_avg[1], w_avg[2]])
        dq = 0.5 * quat_multiply(self.q, omega) * dt
        self.q = quat_normalize(self.q + dq)
        self.Q.append(self.q.copy())
        self._w_last = w
        self.t_prev = t
        if len(self.P) > MAX_BUFFER:
            self.A = self.A[-MAX_BUFFER:]
            self.V = self.V[-MAX_BUFFER:]
            self.P = self.P[-MAX_BUFFER:]
            self.Q = self.Q[-MAX_BUFFER:]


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
    parser.add_argument("--quiet-gate", type=float, default=QUIET_GATE,
                        help="rad/s gyro RMS accepted for the calibration window")
    parser.add_argument("--out", default="artifacts/sport_xms_probe/live_traj_matplotlib")
    parser.add_argument("--save-png", default="", help="save the final figure to this PNG and exit (no window)")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.duration_ms = max(500, min(args.duration_ms, 600000))
    global QUIET_GATE
    QUIET_GATE = args.quiet_gate
    request_id = uuid.uuid4().hex[:12]
    nonce = uuid.uuid4().hex
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    state = SharedState(request_id=request_id, nonce=nonce, duration_ms=args.duration_ms,
                        raw_log=str(outdir / f"live_traj_{time.strftime('%Y%m%d_%H%M%S')}.log"))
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

    print(f"READY: {args.duration_ms // 1000}s of SportXms IMU "
          f"(device: {state.device_info.get('device_model', '?')})", flush=True)
    print("Phase 1: keep the band still until CALIBRATING turns into 'integrating…'", flush=True)

    integrator = LiveIntegrator()

    fig = plt.figure(figsize=(10, 7))
    ax = fig.add_subplot(111, projection="3d")
    ax.set_xlabel("X (m)")
    ax.set_ylabel("Y (m)")
    ax.set_zlabel("Z (m)")
    ax.set_title("Mi Band 9 Live Trajectory (matplotlib)")
    ax.grid(True)
    line, = ax.plot([], [], [], color="#1f77b4", lw=1.4)
    start_marker = ax.scatter([], [], [], color="#69f0a6", s=50)
    end_marker = ax.scatter([], [], [], color="#ff667f", s=60)
    axes_lines = [ax.plot([], [], [], color=c, lw=2.5)[0] for c in ("#d62728", "#2ca02c", "#9467bd")]

    def update(_frame: int) -> None:
        with lock:
            new = packets[:]
            packets.clear()
        if new:
            for payload in new:
                integrator.add_samples(build_samples(payload))
        ax.set_title(f"Mi Band 9 Live Trajectory — {integrator.status}")
        if not integrator.inited:
            return
        P = integrator.P
        Q = integrator.Q[-1]
        line.set_data(P[:, 0], P[:, 1])
        line.set_3d_properties(P[:, 2])
        start_marker._offsets3d = (P[0:1, 0], P[0:1, 1], P[0:1, 2])
        end_marker._offsets3d = (P[-1:, 0], P[-1:, 1], P[-1:, 2])
        current = P[-1]
        R = quat_to_rotmat(Q)
        length = max(0.05, float(np.ptp(P)) * 0.12)
        for j, h in enumerate(axes_lines):
            endpoint = current + length * R[:, j]
            h.set_data([current[0], endpoint[0]], [current[1], endpoint[1]])
            h.set_3d_properties([current[2], endpoint[2]])
        margin = max(0.05, float(np.ptp(P)) * 0.08)
        ax.set_xlim(P[:, 0].min() - margin, P[:, 0].max() + margin)
        ax.set_ylim(P[:, 1].min() - margin, P[:, 1].max() + margin)
        ax.set_zlim(P[:, 2].min() - margin, P[:, 2].max() + margin)

    anim = FuncAnimation(fig, update, interval=100, cache_frame_data=False)

    if args.save_png:
        deadline = time.time() + args.duration_ms / 1000.0 + 5.0
        while time.time() < deadline and not state.complete:
            time.sleep(0.2)
        update(0)
        fig.savefig(args.save_png, dpi=130)
        print(f"trajectory saved to {args.save_png}", flush=True)
        logcat.terminate()
        return 0

    print("close the window to stop", flush=True)
    plt.show()
    logcat.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
