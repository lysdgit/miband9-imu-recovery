# Mi Band 9 HF IMU Recovery Workspace

Experimental public fork for recovering and productizing a 100 Hz Xiaomi Smart Band 9 / Mi Band 9 NFC IMU stream.

This is not an upstream-ready Gadgetbridge feature branch. It is a research fork with a side-by-side debug package, a headless Android agent, a Mac/Linux CLI, and public-safe documentation of the research chain.

## Current result

- `hfimucli` can reach Xiaomi/Gadgetbridge app-layer `INITIALIZED` using imported known-good state.
- RFCOMM/SPP port 5 control/init path is proven, but not treated as the high-rate IMU solution.
- GameSir/HID state-machine probing was implemented and bounded; normal initialized state did not reproduce a usable controller surface.
- Mi Fitness SportXms / Just Dance `sportType=812` is the verified route for official `WearSensorData` accel + gyro callbacks.
- The stream is validated at 100 sample/s from per-sample timestamps, with real motion-sensitive XYZ ranges.
- A local browser live dashboard renders a band-like model and supports calibration anchors.

## Public-safe starting points

1. `docs/recovery/PUBLIC_RESEARCH_CHAIN_20260530.md` — current full research/software chain.
2. `docs/recovery/RECOVERY_STATE.md` — current state and safety boundary.
3. `docs/recovery/path-reconstruction.md` — updated path reconstruction from old dead ends to the SportXms success route.
4. `docs/recovery/firmware-state-machine-recon-20260529.md` — historical firmware/GameSir recon, now annotated with the newer SportXms result.
5. `tools/miband9ctl/miband9ctl/cli.py` — CLI parser and command surface.
6. `tools/miband9ctl/live_sportxms_web.py` — local live IMU dashboard.

## Software chain

```text
Mi Band 9 + Mi Fitness selected device = Band 9, connected
  -> SportXmsService / Just Dance sportType=812
  -> WearSensorData accel[] + gyro[] callbacks
  -> hfimucli side-by-side Android agent
  -> ADB/logcat + miband9ctl parser
  -> local live dashboard / future controller mapper
  -> virtual Xbox 360 / XInput-compatible output
```

## Safety boundary

This repo intentionally excludes local/private artifacts:

- `artifacts/`
- APKs/AABs/keystores
- auth keys, pairing keys, tokens, signed URLs
- Mi Fitness / Gadgetbridge private database dumps
- exact device/account identifiers
- firmware blobs unless redistribution is explicitly safe

If proof is needed, use public-safe summaries, hashes, counts, and generated docs. Do not paste private credentials or raw phone artifacts into GitHub issues, docs, commits, or logs.

## Upstream relation

The base project is Gadgetbridge. This fork remains under the original licenses and keeps the upstream codebase intact where possible. The research-specific additions are local to this branch and are not presented as a polished upstream contribution.

---

## 追加说明：本 fork（lysdgit）相对上游（glasses666）的修改与新访客复刻指南

### 一、相对上游做了哪些修改

**Android 端（`main` 分支，commit `91eb907`）**

- 修复 hfimucli 前台服务在 Android 14（targetSDK 34）的两个崩溃：
  - `MissingForegroundServiceTypeException`：manifest 的 service 增加 `android:foregroundServiceType="connectedDevice"`，`HfImuCliService` 在 API 29+ 调用 `startForeground(id, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)`
  - `ForegroundServiceStartNotAllowedException`：无头 App（无启动器 Activity）不允许从后台自启前台服务——使用前需先用 `adb shell am start -n nodomain.freeyourgadget.gadgetbridge.hfimucli/.activities.SettingsActivity` 拉起一次 Activity，进入前台豁免状态后再发 CLI 广播

**工具链（`optimize-1` 分支，3 个功能 commit）**

- Python 3.8 + 中文 Windows 兼容：`adb.py` 统一 UTF-8 解码 adb 输出（原 GBK locale 会让 subprocess 读取线程崩溃）、自动定位 adb.exe（PATH → `%LOCALAPPDATA%\Android\Sdk\platform-tools` → Downloads）、`imu_static_calibration.py` 兼容 UTF-16/cp936 的 probe JSON（PowerShell `>` 重定向产物）
- `cli.py` 保留 probe 逐样本值（`*_values` 字段）——手势识别依赖逐样本数据
- 新增工具：
  - `tools/miband9ctl/motion_gesture_probe.py` — 段级手势识别
  - `tools/trajectory_display.py` — 离线轨迹显示（`imu_main.m` 的 Python 移植）
  - `tools/miband9ctl/live_trajectory_web.py` — 浏览器实时轨迹仪表盘
  - `tools/miband9ctl/live_trajectory_matplotlib.py` — matplotlib 实时轨迹窗口（两阶段：先静置校准再积分）

### 二、新访客复刻指南

**开发环境**

| 项 | 要求 |
|---|---|
| Python | **3.8+**（工具已按 3.8 兼容，无需新版） |
| ADB | platform-tools（`adb devices` 能看到手机即可，脚本会自动定位 adb.exe） |
| 手机 | Android（已验证小米 2312DRAABC / HyperOS），无线调试或 USB 均可 |
| 手环 | 小米手环 9 NFC（`M2346B1` / `miwear.watch.n66nfc`） |
| 官方 App | Mi Fitness（`com.mi.health`）已安装，手环为其**当前连接设备** |

**操作步骤**

```bash
# 1. 编译安装 hfimucli agent（GitHub Actions: build-hfimucli.yml，或本地）
./gradlew :app:assembleMainlineHfimucli
adb install app/build/outputs/apk/mainline/hfimucli/*.apk

# 2. 进入工具目录，初始化（授权 + enable-debug + start-service）
cd tools/miband9ctl
python -m miband9ctl setup

# 3. Android 14 无头豁免（仅首次/服务被杀后需要）
adb shell am start -n nodomain.freeyourgadget.gadgetbridge.hfimucli/.activities.SettingsActivity

# 4. 采集 10 秒 IMU（保持手环佩戴；每包 10 accel + 10 gyro，约 100Hz）
python -m miband9ctl band sport-xms-probe --start --capture-ms 10000 --json > probe.json

# 5.（可选）静态校准：采集时手环平放桌面完全不动 15 秒
python -m miband9ctl band sport-xms-probe --start --capture-ms 15000 --json > probe.json
python imu_static_calibration.py probe.json -o calibration.json

# 6. 段级手势识别
python motion_gesture_probe.py probe.json --calibration calibration.json

# 7. 轨迹显示
python trajectory_display.py --input probe.json          # 离线 PNG + GIF
python live_trajectory_matplotlib.py                     # 实时窗口（两阶段）
python live_sportxms_web.py                             # 手环模型仪表盘（8765 端口）
python live_trajectory_web.py                            # 实时轨迹网页（8766 端口）
```

**功能一览**

| 入口 | 功能 |
|---|---|
| `python -m miband9ctl doctor` | 自检（adb / 设备 / 包） |
| `python -m miband9ctl setup` | 授权 + enable-debug + start-service |
| `python -m miband9ctl band scan` | 扫描（小米限制下可能失败，bonded 列表更有效） |
| `python -m miband9ctl band sport-xms-probe --start --capture-ms N` | SportXms(812) IMU 采集 |
| `python -m miband9ctl band port-probe` | RFCOMM 端口探测（绕过 Mi Fitness 的实验路径） |
| `python -m miband9ctl band gamesir-probe` | GameSir 手柄 BLE 探测 |
| `python motion_gesture_probe.py` | 段级手势识别（static/lift/flick/rotation） |
| `python trajectory_display.py` | 离线轨迹（mat 或 probe JSON 输入） |
| `python live_trajectory_matplotlib.py` | matplotlib 实时轨迹（先静置校准再积分） |
| `python live_sportxms_web.py` | 浏览器手环模型 + accel/gyro 曲线仪表盘 |
| `python live_trajectory_web.py` | 浏览器实时轨迹（双积分） |

**已知限制（使用前必读）**

- 纯双积分无修正，位置漂移快（1mg 零偏约 10 秒漂 0.5 米）——轨迹适合看运动形状，不适合当测量仪；实时轨迹版需**先静置等标题变为 integrating 再甩腕**
- yaw 是陀螺相对积分，**无磁力计**，不是绝对指南针
- 手势识别阈值（`--flick-thr` / `--rot-thr`）需按个人佩戴习惯微调
- 每次采集前确保 Mi Fitness 在运行且手环是它的当前设备（agent 走 Mi Fitness 的 binder 通道）
- 采集结束记得停止运动模式，避免 sportType=812 持续占用
