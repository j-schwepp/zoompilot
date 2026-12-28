# Zoompilot Sentry Mode

Standalone low-power parking Sentry Mode for **Comma 4 (`mici`)** on Zoompilot.

Instead of running the full openpilot stack while parked, Sentry Mode replaces openpilot at boot via `/data/continue.sh` when `/data/sentry_mode` is present—dropping CPU/GPU/memory power, silencing the cooling fan while cool, monitoring IMU and dual cameras, recording hardware-encoded H.264 clips, and delivering alerts over Wi-Fi or LTE.

## Demo Video

https://github.com/user-attachments/assets/6225733b-66a7-412a-a9f1-5fdf89bf36e1

Walkthrough: enabling Sentry Mode from the Device settings screen, armed idle (`12.2V`), a simulated parking-lot bump event, email alert delivery with inline front + IR cabin photos and video attachments, reviewing multiple captures in the on-device gallery, and rebooting back to Zoompilot.

## Key Features

- **Low-Power Standalone Runtime:** Offlines the big CPU cluster (`cpu4`–`cpu7`), sets the little cluster to `powersave`, enables GPU/DDR devfreq power collapse, turns off cabin IR LEDs at idle, and auto-sleeps the OLED (`brightness=0` + `bl_power=4`). Wi-Fi remains enabled by default to offload uploads and SSH from LTE.
- **On-Demand Panda Cooling Fan:** Holds a single persistent `Panda` handle with a `2 Hz` heartbeat keepalive (keeping Panda's `2 s` hardware heartbeat-lost failsafe active—never calls `set_heartbeat_disabled()`). Keeps the fan **off (`0%`)** below `62 °C`, ramps linearly `25%` → `100%` up to `92 °C`, turns back off at `58 °C`, and falls back to `30%` if SoC thermal zones cannot be read.
  - Reads cached allowlisted SoC/PMIC sysfs zones (`cpu*-usr`, `gpu*-usr`, `ddr*-usr`, `pm8998_tz`, `pm8005_tz`), excluding Qualcomm `lmh-dcvs*` dummy threshold zones.
  - Shares the same persistent SPI handle with `voltage_guard.py` (`allow_panda=False` when fan control is active) to prevent `/dev/spidev0.0` contention and `STM_RST_N` reset races.
- **Multi-Sensor Detection:**
  - **IMU:** Bump (`accel_delta_mps2`) and sustained-tilt (`tilt_delta_deg` for `tilt_sustain_sec`) detection with EMA gravity baseline and cooldown gating.
  - **Vision Motion Patrol:** Duty-cycled front (`narrowRoad`) and IR cabin (`cabin`) patrol gated on hardware `camerad` auto-exposure convergence (`frameId >= 10` and stable exposure/gain) with per-camera thresholds and gain-normalized diffing to ignore AE/IR ramps.
- **Hardware H.264 Dual-Camera Video:** Captures `30 s` `720p` `20 fps` clips from both cameras in a single `camerad` + `encoderd --stream` session (with piped `ffmpeg` fallback).
  - **3-tier LTE email fallback:** Full HD clips → compact LTE preview (`400×224`, `6 fps`, resized `640 px` inline JPEGs) → photo-only fallback (does not consume daily video budget), with a `30 min` slow-LTE cooldown after timeouts.
- **Alerts & Notifications:**
  - **Email (SMTP / Resend):** Inline front + cabin photos plus MP4 attachments, RFC 5322 envelope address parsing, and an automatic note banner when a follow-up event sends a photo-only alert while an earlier event is already recording video.
  - **ntfy Push:** Private topic generator with on-device QR pairing.
  - **Discord Webhooks:** Optional webhook alerts with camera attachments and retry queue.
- **12V Low-Voltage Guard:** Monitors external supply voltage with configurable cutoff presets (`11.8V`–`12.8V`), sustain timer, shutdown warning alerts, and clean `sudo poweroff`.
- **On-Device Touch UI & Phone Web Setup:** Native `mici` interface with live voltage/network status, Capture Review gallery (linked front/cabin photos + MP4 playback), bulk delete and automatic retention pruning, on-device keyboard, and a local Phone Setup web server for browser configuration.
- **Remote Access:** Manages standalone `athenad` by default for SSH over LTE (`ssh.comma.ai`) and includes `remote_view.py` for browser-based DRM screen viewing, remote evdev touch injection, and capture/drive browsing with idle/sleep LTE bandwidth guards.

## Installation

On the Comma 4 (from `/data/openpilot`):

```bash
bash /data/openpilot/tools/sentry/install_device.sh
```

What it does:
1. Backs up `/data/continue.sh` to `/data/continue.sh.bak` (if not already backed up).
2. Idempotently installs the Sentry Mode boot gate into `/data/continue.sh` (with a **3-crash-in-30s boot-loop safety fallback** that removes `/data/sentry_mode`, restores CPU/GPU/radio state, and boots normal openpilot).
3. Creates `/data/sentry/config.json` from `config.example.json` (`0600` permissions) if one does not already exist.

Optional flags:

```bash
bash /data/openpilot/tools/sentry/install_device.sh \
  --continue-path /data/continue.sh \
  --data-dir /data/sentry \
  --repo-dir /data/openpilot
```

To uninstall and restore the original `/data/continue.sh`:

```bash
bash /data/openpilot/tools/sentry/install_device.sh --uninstall
```

## Enabling & Disabling Sentry Mode

- **On-device UI:** Open **Device** settings in Zoompilot and tap **Enable Sentry Mode** (creates `/data/sentry_mode` and reboots). Inside Sentry Mode, tap the power icon and slide to exit back to Zoompilot.
- **Over SSH:**
  - Enter Sentry Mode: `touch /data/sentry_mode && sync && sudo reboot`
  - Return to openpilot: `rm -f /data/sentry_mode && sync && sudo reboot`

## Configuration

Live config lives at `/data/sentry/config.json` and is deep-merged over `DEFAULT_CONFIG` in [config.py](./config.py) (see [config.example.json](./config.example.json) for a clean template). You can edit it from the **Phone Web Setup** screen on the device or directly over SSH.

| Section | Purpose | Key Defaults |
| --- | --- | --- |
| `imu` | Bump & sustained-tilt thresholds, EMA baseline, grace period | `accel_delta_mps2: 0.6`, `tilt_delta_deg: 2.5`, `tilt_sustain_sec: 3.0`, `startup_grace_sec: 30` |
| `motion` | Duty-cycled camera patrol and per-camera sensitivity | `enabled: true`, `patrol_interval_sec: 30`, `vigilant_window_sec: 45`, `cameras: ["front", "driver"]` |
| `capture` | Output dir, arming delay, heartbeat, cooldown, storage retention | `arming_delay_sec: 90`, `cooldown_sec: 60`, `heartbeat_interval_sec: 3600`, `max_storage_mb: 1024`, `retention_days: 14` |
| `video` | Hardware H.264 clip duration, bitrate, upload limits, LTE fallback | `enabled: true`, `duration_sec: 30`, `fps: 20`, `bitrate_bps: 1000000`, `max_daily_uploads: 25`, `max_upload_mb: 10.0`, `compact_upload_fallback: true` |
| `email` | SMTP or Resend delivery (inline photos + MP4 attachments) | `enabled: false`, `provider: "smtp"`, `smtp_port: 587`, `timeout_sec: 90` |
| `ntfy` | Push notifications with private topic & QR pairing | `enabled: false`, `server_url: "https://ntfy.sh"`, `timeout_sec: 15` |
| `discord` | Webhook alert delivery | `enabled: false`, `attach_all_cameras: true`, `timeout_sec: 15` |
| `power_and_ui` | Display sleep, CPU/radio tuning, on-demand fan, `athenad` SSH | `screen_timeout_sec: 15`, `disable_wifi: false`, `offline_big_cores: true`, `cpu_governor: "powersave"`, `enable_athenad: true`, `fan_on_demand: true`, `fan_on_temp_c: 62.0`, `fan_off_temp_c: 58.0`, `fan_max_temp_c: 92.0` |
| `voltage_guard` | 12V low-voltage cutoff and clean auto-shutdown | `enabled: true`, `min_voltage_v: 12.8`, `sustain_sec: 120`, `poll_interval_sec: 15`, `send_shutdown_alert: true` |

## Remote Screen View & Touch (`remote_view.py`)

Stream the Comma 4 DRM display, inject touch/swipes, wake the OLED, and browse Sentry captures or `qcamera.ts` drive clips from your laptop browser over an SSH port forward (loopback only, same-origin CSRF-guarded):

**Over local Wi-Fi / LAN:**

```bash
ssh -L 8099:127.0.0.1:8099 comma@<DEVICE_IP> \
  "sudo /usr/local/venv/bin/python /data/openpilot/tools/sentry/remote_view.py"
```

**Over LTE (`ssh.comma.ai`):**

```bash
ssh -i ~/.ssh/id_ed25519 \
  -o "ProxyCommand=ssh -i ~/.ssh/id_ed25519 -W %h:%p %h@ssh.comma.ai" \
  -L 8099:127.0.0.1:8099 \
  comma@<DONGLE_ID> \
  "sudo /usr/local/venv/bin/python /data/openpilot/tools/sentry/remote_view.py"
```

Then open `http://127.0.0.1:8099`.

Common flags:
- `--port 8099` — HTTP bind port
- `--rotate 270` — Display rotation (`0`, `90`, `180`, `270`)
- `--idle-timeout 900` — Auto-exit after N idle seconds (`0` disables; browser also auto-pauses when hidden, idle for 5 min, or OLED is asleep, and displays a status overlay with Resume/Wake/Retry)
- `--mock` — Run with synthetic screen and mock touch injector

The server also auto-exits when its SSH stdin pipe closes, preventing orphaned background streams from draining LTE data.

## Local Development & Testing (WSL / PC)

Launch the interactive mock loop (swaps between openpilot UI and Sentry Mode UI using `SENTRY_FLAG_PATH`):

```bash
bash tools/sentry/run_local_wsl.sh
```

Mock keyboard shortcuts: `[B]` Bump, `[T]` Tilt, `[H]` Heartbeat, `[F]` Failed HB, `[M]` Motion, `[A]` Arm now, `[C]` Captures, `[Q]` ntfy QR, `[E]` Email, `[W]` Web Setup, `[V]` Toggle `13.4V`/`12.4V`, `[S]` Sleep.

Run the unit test suite:

```bash
pytest tools/sentry/test_sentry.py -q
```

## File Layout

| File | Role |
| --- | --- |
| `sentry_main.py` | Main daemon orchestrating IMU, motion patrol, capture/video workers, alerts, voltage guard, fan, `athenad`, and UI |
| `sentry_ui.py` | Native `mici` raylib main screen, touch loop, and lifecycle |
| `ui_screens.py` | Capture Review gallery (photo + MP4 playback), settings, delete/retention dialogs, and QR screens |
| `ui_hook.py` | Integration hook linked from Zoompilot's `device_layout.py` |
| `mici_keyboard_ui.py` | Standalone `mici` on-screen keyboard for email/setup entry |
| `imu.py` | Standalone `sensord` IMU monitor with bump and sustained-tilt detection |
| `motion.py` | AE-converged VisionIPC motion patrol and gain-normalized diff detector |
| `capture.py` | Reference-counted `camerad` lease manager, still capture, and storage pruning |
| `video.py` | Hardware H.264 `encoderd --stream` capture, MPEG-TS remux, piped `ffmpeg` fallback, compact LTE transcode, daily budget |
| `power.py` | AGNOS power tuning, backlight/IR control, cellular MTU tuning, standalone `athenad`, and `SentryFanController` |
| `voltage_guard.py` | Supply voltage guard and rate-limited internal Panda reset helper |
| `email_notifier.py` | SMTP / Resend email alerts with inline photos, MP4 attachments, and note banners |
| `notifier.py` | `ntfy` push notifications |
| `discord_notifier.py` | Discord webhook notifications |
| `web_setup.py` | Local browser setup server for phone-based configuration |
| `remote_view.py` | SSH-forwarded DRM screen viewer, evdev touch injector, and media browser |
| `config.py` / `config.example.json` | Defaults, deep-merge loading, atomic writes, and secret redaction |
| `env.py` | Mock/device environment helpers and flag transitions |
| `install_device.sh` | Idempotent `/data/continue.sh` boot-gate installer and uninstaller |
| `run_local_wsl.sh` | Local PC/WSL mock runner |
| `test_sentry.py` | Unit and integration test suite |
