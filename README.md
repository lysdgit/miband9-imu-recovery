# Mi Band 9 HF IMU recovery fork

This public fork documents and prototypes a Xiaomi Smart Band 9 / Mi Band 9 NFC high-frequency IMU path.

Current verified result: Mi Fitness SportXms / Just Dance `sportType=812` can provide official `WearSensorData` accel + gyro callbacks at 100 sample/s when the Band 9 is selected and connected in Mi Fitness. The branch also includes a side-by-side `hfimucli` Android agent, `miband9ctl` CLI tooling, and a local live dashboard.

Start with:

- [`README.HF_IMU_RECOVERY.md`](README.HF_IMU_RECOVERY.md)
- [`docs/recovery/PUBLIC_RESEARCH_CHAIN_20260530.md`](docs/recovery/PUBLIC_RESEARCH_CHAIN_20260530.md)
- [`docs/recovery/RECOVERY_STATE.md`](docs/recovery/RECOVERY_STATE.md)

Public safety note: this fork intentionally excludes auth keys, private app databases, exact device/account identifiers, signed URLs, APKs, firmware blobs, keystores, and local raw artifacts.

---

# 本 fork（lysdgit）完整使用文档

> 更多研究链细节见 [README.HF_IMU_RECOVERY.md](README.HF_IMU_RECOVERY.md)（原版研究文档，未改动）。

## 一、相对上游（glasses666）做了哪些修改

**Android 端（commit `91eb907`）**

- 修复 hfimucli 前台服务在 Android 14（targetSDK 34）的两个崩溃：
  - `MissingForegroundServiceTypeException`：manifest 的 service 增加 `android:foregroundServiceType="connectedDevice"`，`HfImuCliService` 在 API 29+ 调用 `startForeground(id, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)`
  - `ForegroundServiceStartNotAllowedException`：无头 App（无启动器 Activity）不允许从后台自启前台服务——使用前需先用 `adb shell am start -n nodomain.freeyourgadget.gadgetbridge.hfimucli/.activities.SettingsActivity` 拉起一次 Activity，进入前台豁免状态后再发 CLI 广播

**工具链（commits `9f3fc54` / `5b88bd3` / `88bc96c` / `1ad454f`）**

- Python 3.8 + 中文 Windows 兼容：`adb.py` 统一 UTF-8 解码 adb 输出（原 GBK locale 会让 subprocess 读取线程崩溃）、自动定位 adb.exe（PATH → `%LOCALAPPDATA%\Android\Sdk\platform-tools` → Downloads）、`imu_static_calibration.py` 兼容 UTF-16/cp936 的 probe JSON（PowerShell `>` 重定向产物）
- `cli.py` 保留 probe 逐样本值（`*_values` 字段）——手势识别依赖逐样本数据
- 新增工具（见下方工具清单）

**CI（commit `bfd2e51`）**

- `build-hfimucli.yml` 仅保留 `workflow_dispatch` 手动触发——push 不再自动编译，需要 APK 时去 GitHub Actions 页面手动 Run workflow

## 二、新访客复刻指南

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
# 1. 编译安装 hfimucli agent（GitHub Actions: build-hfimucli.yml 手动触发，或本地 gradlew）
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

# 6b. 手势教学（逐个录入）：菜单选手势 → 按回车开始采集 3 秒 → 自动追加进模板
#     依次录入 static / left-rotate / right-rotate / up-shake / down-shake
python gesture_teach.py teach
python gesture_teach.py classify gestures.json --templates gesture_templates.json

# 7. 轨迹显示
python trajectory_display.py --input probe.json          # 离线 PNG + GIF
python live_trajectory_matplotlib.py                     # 实时窗口（两阶段）
python live_sportxms_web.py                             # 手环模型仪表盘（8765 端口）
python live_trajectory_web.py                            # 实时轨迹网页（8766 端口）

# 8. 无线空气鼠标（只移不点）：启动后先静置几秒等提示变为 air mouse active，
#    然后转腕移动光标；按住右 Ctrl 归零，Esc 退出
python live_mouse.py
python live_mouse.py --dry-run                          # 只打印位移不移动光标（调试）
```

## 三、tools/ 目录工具清单

### `tools/miband9ctl/` —— 主工具链（日常使用）

| 文件 | 功能 |
|---|---|
| `miband9ctl/cli.py` + `adb.py` + `result.py` | **主 CLI**：`python -m miband9ctl setup / band scan / band sport-xms-probe / band port-probe / band gamesir-probe / state import` 等，通过 adb 广播驱动手机上的 hfimucli agent |
| `live_sportxms_web.py` | **浏览器仪表盘**（端口 8765）：手环 3D 模型 + accel/gyro 曲线 + 手势识别 |
| `live_trajectory_web.py` | **浏览器实时轨迹**（端口 8766）：浏览器端双积分画轨迹 |
| `live_trajectory_matplotlib.py` | **matplotlib 实时轨迹窗口**：两阶段（先静置校准再积分），推荐 |
| `live_mouse.py` | **无线空气鼠标**（只移不点）：陀螺 yaw/pitch 相对积分 → 光标位移；按住右 Ctrl 归零、Esc 退出 |
| `motion_gesture_probe.py` | **段级手势识别**：采集 JSON → static/lift/flick_left/right/up/down/forward/back/rotation_x/y/z 事件序列 |
| `gesture_teach.py` | **手势教学（逐个录入）**：`teach` 菜单选手势 → 现场采集 3 秒自动追加进模板；`classify` 用模板分类新采集 |
| `imu_static_calibration.py` | **静态校准**：静置采集 → 陀螺零偏/重力矢量/门限 JSON |
| `vibration_gate_probe.py` | **震动门标定实验**：静止→find-band 震动→静止，标定"震动期间冻结姿态"门限 |
| `tests/` | 单元测试（test_cli、test_adb 等） |

### `tools/trajectory_display.py` —— 离线轨迹显示

B站教程 `imu_main.m`（ICM45686 + MATLAB）的 Python 移植：读 ICM45686 的 mat 文件**或**手环 probe JSON → 四元数姿态 → 线加速度 → 速度 → 位置积分 → 静态 PNG + 动画 GIF。自动找最静窗口做零偏/姿态初始化。

### `tools/imu/` —— A5 协议命令工具（上游研究遗留）

| 文件 | 功能 |
|---|---|
| `send_imu_cmd.py` | 向 App 发 Xiaomi A5 协议的 IMU 命令（SessionConfig/Data 包，自动算 CRC16）——热更新/低延迟实验路径，**非**当前主路线 |
| `live_imu_forwarder.py` | IMU 数据转发器 |

这组走"绕过 SportXms 直接配 A5 协议"的实验路线，SportXms(812) 成功后基本不用。

### `tools/firmware/` —— 固件分析工具（上游研究遗留，危险）

| 文件 | 功能 |
|---|---|
| `patch_firmware.py` | 固件二进制字节替换（如把 ODR 配置改掉）——**危险操作**，脚本自身明确警告 |
| `scan_lsm6dso_code.py` | 在固件里扫 LSM6DSO IMU 芯片代码 |
| `search_odr.py` | 搜固件里的采样率配置 |

这组是早期"改固件提采样率"路线的考古工具，SportXms 路线验证后已废弃，保留作研究记录。

## 四、已知限制（使用前必读）

- 纯双积分无修正，位置漂移快（1mg 零偏约 10 秒漂 0.5 米）——轨迹适合看运动形状，不适合当测量仪；实时轨迹版需**先静置等标题变为 integrating 再甩腕**
- 空气鼠标（`live_mouse.py`）的 yaw/pitch 是相对积分，长时间使用会漂——**按住右 Ctrl 归零**即可；启动时需先静置几秒完成零偏锁定
- yaw 是陀螺相对积分，**无磁力计**，不是绝对指南针
- 手势识别阈值（`--flick-thr` / `--rot-thr`）需按个人佩戴习惯微调
- 每次采集前确保 Mi Fitness 在运行且手环是它的当前设备（agent 走 Mi Fitness 的 binder 通道）
- 采集结束记得停止运动模式，避免 sportType=812 持续占用

---


The upstream Gadgetbridge README continues below for license/project context.

Gadgetbridge is now hosted on [codeberg.org](https://codeberg.org/Freeyourgadget/Gadgetbridge/).

<a href="https://codeberg.org/Freeyourgadget/Gadgetbridge/">
    <img alt="Get it on Codeberg" src="https://get-it-on.codeberg.org/get-it-on-blue-on-white.png" height="60">
</a>

Gadgetbridge
============

Gadgetbridge is an Android (5.0+) application which will allow you to use your
Pebble, Mi Band, Amazfit Bip and HPlus device (and more) without the vendor's closed source application
and without the need to create an account and transmit any of your data to the
vendor's servers.

[Homepage](https://gadgetbridge.org) - [Blog](https://blog.freeyourgadget.org) - <a rel="me" href="https://social.anoxinon.de/@gadgetbridge">Mastodon</a>

[![Donate](https://liberapay.com/assets/widgets/donate.svg)](https://liberapay.com/Gadgetbridge/donate)


[![Translate](https://hosted.weblate.org/widgets/freeyourgadget/-/gadgetbridge/svg-badge.svg)](https://hosted.weblate.org/projects/freeyourgadget/gadgetbridge)

## Code Licenses

* Gadgetbridge is licensed under the AGPLv3
* Files in app/src/main/java/net/osmand/ and app/src/main/aidl/net/osmand/ are licensed under the GPLv3 by OsmAnd BV
* Files in app/src/main/java/org/bouncycastle are licensed under the MIT license by The Legion of the Bouncy Castle Inc.

## Download

[<img src="https://f-droid.org/badge/get-it-on.png" alt="Get it on F-Droid" height="80">](https://f-droid.org/app/nodomain.freeyourgadget.gadgetbridge)

- [Nightly releases](https://freeyourgadget.codeberg.page/fdroid/repo?fingerprint=CD381ECCC465AB324E21BCC335895615E07E70EE11E9FD1DF3C020C5194F00B2)
    - Nightly releases are updated more frequently and may be less stable than standard releases, and they are distributed by our F-Droid repository unlike standard releases. 
- [List of changes](https://codeberg.org/Freeyourgadget/Gadgetbridge/src/master/CHANGELOG.md)

## Supported Devices

Please see the [Gadgets](https://gadgetbridge.org/gadgets/) page on the website for a complete list of supported devices.

## Features

Please see the [Features](https://gadgetbridge.org/basics/features/) page on the website.

## Authors
### Core Team (in order of first code contribution)

* Andreas Shimokawa
* Carsten Pfeiffer
* Daniele Gobbetti
* Petr Vaněk

### Additional contributors
* João Paulo Barraca (HPlus)
* Vitaly Svyastyn (NO.1 F1)
* Sami Alaoui (Teclast H30)
* "ladbsoft" (XWatch)
* Sebastian Kranz (ZeTime)
* Vadim Kaushan (ID115)
* "maxirnilian" (Lenovo Watch 9)
* "ksiwczynski", "mkusnierz", "mamutcho" (Lenovo Watch X Plus)
* Andreas Böhler (Casio)
* Jean-François Greffier (Mi Scale 2)
* Johannes Schmitt (BFH-16)
* Lukas Schwichtenberg (Makibes HR3)
* Daniel Dakhno (Fossil Q Hybrid, Fossil Hybrid HR)
* Gordon Williams (Bangle.js)
* Pavel Elagin (JYou Y5)
* Taavi Eomäe (iTag)
* Erik Bloß (TLW64)
* Yukai Li (Lefun)
* José Rebelo (Roidmi, Sony Headphones, Miband 7)
* Arjan Schrijver (Fossil Hybrid HR watchfaces)

## Contribute

Contributions are welcome, be it feedback, bug reports, documentation, translation, research or code. Feel free to work
on any of the open [issues](https://codeberg.org/Freeyourgadget/Gadgetbridge/issues);
just leave a comment that you're working on one to avoid duplicated work.

[Developer documentation](https://codeberg.org/Freeyourgadget/Gadgetbridge/wiki/Developer-Documentation) - [Support for a new Device](https://codeberg.org/Freeyourgadget/Gadgetbridge/wiki/Support-for-a-new-Device) - [New Device Tutorial](https://codeberg.org/Freeyourgadget/Gadgetbridge/wiki/New-Device-Tutorial)

Translations can be contributed via https://hosted.weblate.org/projects/freeyourgadget/gadgetbridge/

## Community

If you would like to get in touch with other Gadgetbridge users and developers outside of Codeberg, you can do so via:
* Matrix: [`#gadgetbridge:matrix.org`](https://matrix.to/#/#gadgetbridge:matrix.org)

## Do you have further questions or feedback?

Feel free to open an issue on our issue tracker, but please:
- do not use the issue tracker as a forum, do not ask for ETAs and read the issue conversation before posting
- use the search functionality to ensure that your question wasn't already answered. Don't forget to check the **closed** issues as well!
- remember that this is a community project, people are contributing in their free time because they like doing so: don't take the fun away! Be kind and constructive.
- Do not ask for help regarding your own projects, unless they are Gadgetbridge related

## Having problems?

0. Phone crashing during device discovery? Disable Privacy Guard (or similarly named functionality) during discovery.
1. Open Gadgetbridge's settings and check the option to write log files
2. Reproduce the problem you encountered
3. Check the logfile at /sdcard/Android/data/nodomain.freeyourgadget.gadgetbridge/files/gadgetbridge.log
4. File an issue at https://codeberg.org/Freeyourgadget/Gadgetbridge/issues/new/choose and possibly provide the logfile

Alternatively you may use the standard logcat functionality to access the log.
