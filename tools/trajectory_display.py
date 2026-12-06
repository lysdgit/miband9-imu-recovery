#!/usr/bin/env python3
"""Trajectory display for IMU data (Python port of imu_main.m from code_imu_bilibili).

Reads either:
  * a MATLAB v5 .mat file with a `data` matrix [ax ay az gx gy gz ...] of raw
    ICM45686 counts (calibration constants from imu_main.m), or
  * a Mi Band 9 SportXms probe JSON (already physical units after calibration).

Algorithm (same as imu_main.m):
  attitude quaternion from an auto-detected static window
  -> body accel rotated to world frame, gravity removed (linear accel)
  -> trapezoidal velocity integration
  -> trapezoidal position integration

Outputs a static 3D trajectory PNG and, when pillow is available, an animated
GIF playback with body axes attached to the moving point.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Quaternion helpers
# ---------------------------------------------------------------------------

def quat_multiply(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    w1, x1, y1, z1 = q1
    w2, x2, y2, z2 = q2
    return np.array([
        w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
        w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
        w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
    ])


def quat_normalize(q: np.ndarray) -> np.ndarray:
    return q / np.linalg.norm(q)


def quat_to_rotmat(q: np.ndarray) -> np.ndarray:
    w, x, y, z = q
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ])


def euler_to_quat(yaw: float, pitch: float, roll: float) -> np.ndarray:
    cy, sy = math.cos(yaw / 2), math.sin(yaw / 2)
    cp, sp = math.cos(pitch / 2), math.sin(pitch / 2)
    cr, sr = math.cos(roll / 2), math.sin(roll / 2)
    return np.array([
        cr * cp * cy + sr * sp * sy,
        sr * cp * cy - cr * sp * sy,
        cr * sp * cy + sr * cp * sy,
        cr * cp * sy - sr * sp * cy,
    ])


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_mat_data(path: Path) -> Tuple[np.ndarray, Dict[str, Any]]:
    import scipy.io as sio
    mat = sio.loadmat(str(path))
    if "data" not in mat:
        raise SystemExit(f"mat file {path} has no variable 'data'")
    data = np.asarray(mat["data"], dtype=float)
    params = {
        "frequency": 200,
        "sen_accel": 835.918,
        "sen_gyro": 65.536 * 57.2958,
        "gravity": 9.7914,
        "count_no_motion": 3000,
        "k_accel": np.array([1.0, 1.0, 1.0]),
        "k_gyro": np.array([1.0, 1.0, 1.0]),
        "bias_accel": np.array([0.0, 0.0, 0.038]),
    }
    return data[:, :6], params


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


def load_band_samples(path: Path) -> Tuple[np.ndarray, float]:
    """Load Mi Band probe JSON -> (rows [t ax ay az gx gy gz], frequency)."""
    probe = load_json_any(path)
    if isinstance(probe, dict):
        probe = probe.get("data", {}).get("probe", probe.get("probe", probe))
    samples: List[Dict[str, float]] = []
    for packet in probe.get("packets") or []:
        t_values = [float(p) for p in str(packet.get("accel_t_values", "")).split(",") if p.strip()]
        ax = [float(p) for p in str(packet.get("accel_x_values", "")).split(",") if p.strip()]
        ay = [float(p) for p in str(packet.get("accel_y_values", "")).split(",") if p.strip()]
        az = [float(p) for p in str(packet.get("accel_z_values", "")).split(",") if p.strip()]
        gx = [float(p) for p in str(packet.get("gyro_x_values", "")).split(",") if p.strip()]
        gy = [float(p) for p in str(packet.get("gyro_y_values", "")).split(",") if p.strip()]
        gz = [float(p) for p in str(packet.get("gyro_z_values", "")).split(",") if p.strip()]
        for i in range(len(t_values)):
            samples.append({
                "t": t_values[i] / 1e3,  # microseconds -> ms
                "ax": ax[i], "ay": ay[i], "az": az[i],
                "gx": gx[i], "gy": gy[i], "gz": gz[i],
            })
    if not samples:
        raise SystemExit("no per-sample values in probe JSON (capture with --json)")
    rows = np.array([[s["t"], s["ax"], s["ay"], s["az"], s["gx"], s["gy"], s["gz"]] for s in samples])
    span_ms = rows[-1, 0] - rows[0, 0]
    frequency = (len(rows) - 1) / (span_ms / 1000.0) if span_ms > 0 else 100.0
    return rows, frequency


# ---------------------------------------------------------------------------
# Integration (port of imu_main.m)
# ---------------------------------------------------------------------------

def integrate(rows: np.ndarray, params: Dict[str, Any]) -> Dict[str, np.ndarray]:
    gravity = params["gravity"]
    n = len(rows)
    ax, ay, az = rows[:, 1], rows[:, 2], rows[:, 3]
    gx, gy, gz = rows[:, 4], rows[:, 5], rows[:, 6]
    count = int(params.get("count_no_motion", 1000))
    count = max(50, min(count, n // 4))

    # Auto-detect the quietest window in the first half of the data instead of
    # trusting the head of the file (tutorial captures often move first).
    search_end = max(count, min(n // 2, int(params["frequency"] * 5)))
    best_start, best_score = 0, float("inf")
    for start in range(0, search_end - count + 1, max(1, count // 2)):
        window_gyro = gx[start:start + count] ** 2 + gy[start:start + count] ** 2 + gz[start:start + count] ** 2
        score = float(np.mean(np.sqrt(window_gyro)))
        if score < best_score:
            best_score, best_start = score, start
    print(f"static window: samples {best_start}..{best_start + count} "
          f"(gyro RMS {best_score:.4f} rad/s)")

    bias_gyro = np.array([gx[best_start:best_start + count].mean(),
                          gy[best_start:best_start + count].mean(),
                          gz[best_start:best_start + count].mean()])
    gx = gx - bias_gyro[0]
    gy = gy - bias_gyro[1]
    gz = gz - bias_gyro[2]

    pitch = -math.atan2(ax[best_start:best_start + count].mean(),
                        math.sqrt(ay[best_start:best_start + count].mean() ** 2
                                  + az[best_start:best_start + count].mean() ** 2))
    roll = math.atan2(ay[best_start:best_start + count].mean(),
                      az[best_start:best_start + count].mean())
    q = euler_to_quat(0.0, pitch, roll)

    dt = 1.0 / params["frequency"]
    Q = np.zeros((n, 4))
    A_lin = np.zeros((n, 3))
    V = np.zeros((n, 3))
    P = np.zeros((n, 3))
    Q[0] = q

    for i in range(1, n):
        a = np.array([ax[i], ay[i], az[i]])
        w = np.array([gx[i], gy[i], gz[i]])
        w_last = np.array([gx[i - 1], gy[i - 1], gz[i - 1]])
        R = quat_to_rotmat(Q[i - 1])

        A_lin[i] = (R @ a - np.array([0.0, 0.0, gravity]))
        V[i] = V[i - 1] + 0.5 * (A_lin[i] + A_lin[i - 1]) * dt
        P[i] = P[i - 1] + 0.5 * (V[i - 1] + V[i]) * dt

        w_avg = 0.5 * (w + w_last)
        omega = np.array([0.0, w_avg[0], w_avg[1], w_avg[2]])
        dq = 0.5 * quat_multiply(Q[i - 1], omega) * dt
        Q[i] = quat_normalize(Q[i - 1] + dq)

    return {"Q": Q, "A_lin": A_lin, "V": V, "P": P, "bias_gyro": bias_gyro}


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------

def plot_static(P: np.ndarray, out_png: Path, title: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(9, 7))
    ax = fig.add_subplot(111, projection="3d")
    ax.plot(P[:, 0], P[:, 1], P[:, 2], lw=1.2, color="#1f77b4")
    ax.scatter([P[0, 0]], [P[0, 1]], [P[0, 2]], color="red", s=40, label="start")
    ax.scatter([P[-1, 0]], [P[-1, 1]], [P[-1, 2]], color="green", s=40, label="end")
    ax.set_xlabel("X (m)")
    ax.set_ylabel("Y (m)")
    ax.set_zlabel("Z (m)")
    ax.set_title(title)
    ax.legend()
    ax.grid(True)
    fig.tight_layout()
    fig.savefig(out_png, dpi=130)
    plt.close(fig)
    print(f"static trajectory saved to {out_png}")


def plot_animation(P: np.ndarray, Q: np.ndarray, out_gif: Path, title: str, fps: int = 20) -> bool:
    """Animated playback with body axes; returns True if GIF was written."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.animation import FuncAnimation
    except ImportError:
        return False
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        print("pillow not installed; skipping animation GIF")
        return False

    fig = plt.figure(figsize=(9, 7))
    ax = fig.add_subplot(111, projection="3d")
    ax.set_xlabel("X (m)")
    ax.set_ylabel("Y (m)")
    ax.set_zlabel("Z (m)")
    ax.set_title(title)
    ax.grid(True)
    rng = [P.min() - 0.1, P.max() + 0.1]
    ax.set_xlim(rng[0], rng[1])
    ax.set_ylim(rng[0], rng[1])
    ax.set_zlim(rng[0], rng[1])

    line, = ax.plot([], [], [], color="#1f77b4", lw=1.2)
    point = ax.scatter([], [], [], color="red", s=45)
    axes_lines = [ax.plot([], [], [], color=c, lw=2.5)[0] for c in ("#d62728", "#2ca02c", "#9467bd")]

    step = max(1, len(P) // (fps * 12))

    def update(frame: int):
        idx = min(frame * step, len(P) - 1)
        line.set_data(P[:idx + 1, 0], P[:idx + 1, 1])
        line.set_3d_properties(P[:idx + 1, 2])
        point.set_offsets(np.array([[P[idx, 0], P[idx, 1]]]))
        point.set_3d_properties(P[idx, 2], "z")
        R = quat_to_rotmat(Q[idx])
        base = P[idx]
        for j, h in enumerate(axes_lines):
            endpoint = base + 0.35 * R[:, j]
            h.set_data([base[0], endpoint[0]], [base[1], endpoint[1]])
            h.set_3d_properties([base[2], endpoint[2]])
        ax.set_title(f"{title}  (t = {idx / fps:.2f}s)")
        return (line, point, *axes_lines)

    frames = fps * 12
    anim = FuncAnimation(fig, update, frames=frames, interval=1000 / fps, blit=False)
    out_gif.parent.mkdir(parents=True, exist_ok=True)
    anim.save(out_gif, writer="pillow")
    plt.close(fig)
    print(f"animation saved to {out_gif}")
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="", help="mat file (ICM45686 counts) or band probe JSON")
    parser.add_argument("--out-dir", default="", help="output directory (default: alongside input)")
    parser.add_argument("--no-animation", action="store_true")
    args = parser.parse_args(argv)

    here = Path(__file__).resolve().parent
    input_path = Path(args.input) if args.input else here / "imu_45686.mat"
    if not input_path.exists():
        raise SystemExit(f"input not found: {input_path} (pass --input)")
    out_dir = Path(args.out_dir) if args.out_dir else input_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    if input_path.suffix.lower() == ".mat":
        rows, params = load_mat_data(input_path)
        # raw counts -> physical units (same conversion as imu_main.m)
        sen_accel = params["sen_accel"]
        sen_gyro = params["sen_gyro"]
        k_accel = params["k_accel"]
        k_gyro = params["k_gyro"]
        bias_accel = params["bias_accel"]
        converted = np.column_stack([
            k_accel[0] * rows[:, 0] / sen_accel - bias_accel[0],
            k_accel[1] * rows[:, 1] / sen_accel - bias_accel[1],
            k_accel[2] * rows[:, 2] / sen_accel - bias_accel[2],
            k_gyro[0] * rows[:, 3] / sen_gyro,
            k_gyro[1] * rows[:, 4] / sen_gyro,
            k_gyro[2] * rows[:, 5] / sen_gyro,
        ])
        rows = np.column_stack([
            np.arange(len(converted), dtype=float) / params["frequency"] * 1000.0,
            converted,
        ])
        title = f"IMU trajectory ({input_path.name}, {params['frequency']} Hz)"
    else:
        rows, frequency = load_band_samples(input_path)
        params = {"frequency": frequency, "gravity": 9.81, "count_no_motion": min(1000, len(rows) // 4)}
        title = f"Mi Band 9 trajectory ({input_path.name}, {frequency:.0f} Hz)"

    result = integrate(rows, params)
    P, Q = result["P"], result["Q"]

    print(f"samples: {len(rows)}  frequency: {params['frequency']:.0f} Hz")
    print(f"gyro bias (rad/s): {result['bias_gyro']}")
    print(f"position span: x {P[:, 0].min():.3f}..{P[:, 0].max():.3f} m, "
          f"y {P[:, 1].min():.3f}..{P[:, 1].max():.3f} m, "
          f"z {P[:, 2].min():.3f}..{P[:, 2].max():.3f} m")

    plot_static(P, out_dir / "trajectory_static.png", title)
    if not args.no_animation:
        plot_animation(P, Q, out_dir / "trajectory_animated.gif", title)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
