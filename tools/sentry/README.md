# Zoompilot Sentry Mode

A low-power parking security mode for **Comma 4** on Zoompilot. When enabled, it runs in place of full openpilot while your car is parked so it draws much less power.

## Demo

https://github.com/user-attachments/assets/6225733b-66a7-412a-a9f1-5fdf89bf36e1

Enabling Sentry Mode from Device settings, armed standby at `12.2V`, a simulated parking-lot bump, email alert with photos and clips, capture review on the device, and returning to Zoompilot.

## What It Does

- **Low-power standby:** Turns off unused CPU cores, sleeps the screen when idle, and keeps the cooling fan off while cool. If the device warms up (above `62 °C`), the fan turns on automatically and ramps up as needed. If the temperature sensor cannot be read, the fan safely runs at `30%`.
- **Bump, tilt, and motion alerts:** Watches for hits or tilting with the motion sensor, and periodically checks both the front road camera and cabin IR camera for movement.
- **Dual-camera video clips:** Records 30-second 720p clips from both front and cabin cameras when triggered.
- **Phone and email alerts:** Supports Email (Gmail/SMTP or Resend), **ntfy** push notifications (with QR setup), and Discord webhooks. If LTE is slow, emails automatically fall back to a smaller preview clip or photos only so alerts still arrive.
- **12V battery protection:** Shuts the Comma 4 down cleanly if your 12V supply stays below your chosen voltage cutoff.
- **On-device review & setup:** Browse photos and play clips right on the Comma 4 screen, set auto-delete rules, or adjust settings from your phone browser.
- **Remote access:** Keeps SSH over LTE working and includes an optional browser-based screen viewer with remote touch control.

## Install & Uninstall

Run this once on your Comma 4 over SSH:

```bash
bash /data/openpilot/tools/sentry/install_device.sh
```

This script is safe to run again later. It:
1. Backs up `/data/continue.sh` to `/data/continue.sh.bak` (the first time only).
2. Adds Sentry Mode startup support. If Sentry Mode ever crashes 3 times within 30 seconds, it turns itself off and boots back into normal Zoompilot automatically.
3. Creates `/data/sentry/config.json` from `config.example.json` if you do not have one yet.

To remove it and restore your original startup script:

```bash
bash /data/openpilot/tools/sentry/install_device.sh --uninstall
```

## How to Use

- **Turn on:** In Zoompilot, open **Device** settings and tap **Enable Sentry Mode**. The Comma 4 will reboot into Sentry Mode.
- **Turn off:** In Sentry Mode, tap the power icon and slide to reboot back into Zoompilot.
- **Over SSH (optional):**
  - Enter Sentry Mode: `touch /data/sentry_mode && sync && sudo reboot`
  - Return to Zoompilot: `rm -f /data/sentry_mode && sync && sudo reboot`

## Settings

The easiest way to set up alerts is directly on the Comma 4: open **Settings → Phone Web Setup** and finish setup from your phone browser.

You can also edit `/data/sentry/config.json` directly (see [config.example.json](./config.example.json) for all options):

| Section | What it controls | Main defaults |
| --- | --- | --- |
| `email` | SMTP or Resend email alerts (photos + video clips) | Off, `smtp_port: 587`, `timeout_sec: 90` |
| `ntfy` | Push notifications with a private topic & QR code | Off, `https://ntfy.sh` |
| `discord` | Discord webhook alerts | Off, sends both cameras |
| `video` | Clip length, quality, daily upload cap, slow-LTE fallback | `30 s`, `20 fps`, `25/day`, `10 MB` max |
| `capture` | Arming delay, cooldown, heartbeat, auto-delete storage | `90 s` arming, `60 s` cooldown, `14 days` / `1 GB` |
| `imu` & `motion` | Bump, tilt, and camera motion sensitivity | Both front and cabin cameras on |
| `voltage_guard` | Low-voltage auto-shutdown | On, `12.8V` cutoff for `120 s` |
| `power_and_ui` | Screen sleep, Wi-Fi, remote SSH, and on-demand fan | Wi-Fi on, SSH on, fan on at `62 °C` / off at `58 °C` |

> **Tip:** Wi-Fi stays enabled by default so uploads and SSH use Wi-Fi whenever it is in range instead of LTE.

## Remote Screen View (Optional)

You can view the Comma 4 screen, tap/swipe remotely, wake the display, and browse saved clips in your laptop browser over an SSH tunnel.

**Over Wi-Fi / LAN:**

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

Open `http://127.0.0.1:8099` in your browser. To avoid wasting LTE data, the viewer auto-pauses when the tab is hidden, idle for 5 minutes, or the Comma 4 screen is asleep, and it stops automatically when your SSH session closes (or after 15 minutes idle).

Common options: `--port 8099`, `--rotate 270`, `--idle-timeout 900`, `--mock`.

## License

Copyright (c) 2026-, j-schwepp. Licensed under the MIT License. See [LICENSE.md](../../LICENSE.md) for details.

---

<details>
<summary><strong>Developer info (local testing & file list)</strong></summary>

### Local mock mode (Linux & WSL)

Runs locally without Comma hardware and switches automatically between the openpilot UI and Sentry Mode UI when you toggle modes (no reboot needed). On WSL/Windows, it also sets up WSLg graphics automatically.

```bash
bash tools/sentry/run_local.sh
```

To launch Sentry Mode directly (without the mode switcher):

```bash
PYTHONPATH=. python3 tools/sentry/sentry_main.py --mock
```

For no UI window (daemon only):

```bash
PYTHONPATH=. python3 tools/sentry/sentry_main.py --mock --headless
```

Shortcuts: `[B]` Bump, `[T]` Tilt, `[H]` Heartbeat, `[F]` Failed HB, `[M]` Motion, `[A]` Arm now, `[C]` Captures, `[Q]` ntfy QR, `[E]` Email, `[W]` Web Setup, `[V]` Toggle `13.4V`/`12.4V`, `[S]` Sleep.

### Unit tests

```bash
pytest tools/sentry/test_sentry.py -q
```

### Files

| File | Purpose |
| --- | --- |
| `sentry_main.py` | Main Sentry Mode service |
| `sentry_ui.py`, `ui_screens.py`, `mici_keyboard_ui.py`, `ui_hook.py` | Comma 4 screens, gallery, keyboard, and Device menu hook |
| `imu.py`, `motion.py` | Bump/tilt detection and camera motion patrol |
| `capture.py`, `video.py` | Camera capture, hardware H.264 clip recording, storage cleanup |
| `power.py`, `voltage_guard.py` | Power saving, screen sleep, fan control, remote SSH, voltage cutoff |
| `email_notifier.py`, `notifier.py`, `discord_notifier.py` | Email, ntfy, and Discord alerts |
| `web_setup.py`, `remote_view.py` | Phone setup site and SSH browser viewer/touch control |
| `config.py`, `config.example.json`, `env.py` | Settings loading, defaults, and environment helpers |
| `install_device.sh`, `run_local.sh`, `test_sentry.py` | Device installer, local UI switcher script, and tests |

</details>
