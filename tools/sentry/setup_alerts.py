#!/usr/bin/env python3
"""Interactive CLI setup wizard for Discord Webhook, ntfy QR push, and Email alerts."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)

from tools.sentry.config import generate_ntfy_topic, load_config, redact_webhook_url, save_ntfy_settings, write_config_atomic
from tools.sentry.discord_notifier import send_discord_alert
from tools.sentry.env import get_data_dir, is_mock_mode
from tools.sentry.notifier import send_ntfy_alert
from tools.sentry.capture import capture_frames
from tools.sentry import setup_email


def _prompt(label: str, default: str = "") -> str:
  suffix = f" [{default}]" if default else ""
  val = input(f"{label}{suffix}: ").strip()
  return val if val else default


def _setup_discord(cfg_path: Path, data_dir: Path, mock: bool) -> int:
  cfg, _ = load_config(data_dir)
  d_cfg = cfg["discord"]

  print("\n--- Discord Webhook Setup ---")
  print("In Discord: Server/Channel Settings -> Integrations -> Webhooks -> New Webhook -> Copy URL")
  current = redact_webhook_url(str(d_cfg.get("webhook_url") or ""))
  print(f"Current webhook: {current}")
  new_url = getpass.getpass("Paste Discord webhook URL (blank to keep current): ").strip()
  if new_url:
    d_cfg["webhook_url"] = new_url
  d_cfg["username"] = _prompt("Display name", str(d_cfg.get("username") or "Zoompilot Sentry"))
  en = _prompt("Enable Discord alerts now? (y/n)", "y").lower()
  d_cfg["enabled"] = en.startswith("y")
  write_config_atomic(cfg_path, cfg)
  print(f"Saved Discord config to {cfg_path} (webhook={redact_webhook_url(str(d_cfg['webhook_url']))}, enabled={d_cfg['enabled']})")

  if _prompt("Send a test Discord alert now? (y/n)", "y").lower().startswith("y"):
    res = send_discord_alert(d_cfg, {}, reason="test", mock=mock)
    print(f"Test result: {res}")
  return 0


def _setup_ntfy(cfg_path: Path, data_dir: Path, mock: bool) -> int:
  cfg, _ = load_config(data_dir)
  n_cfg = cfg["ntfy"]

  print("\n--- ntfy Push Setup ---")
  existing_topic = str(n_cfg.get("topic") or "").strip()
  if existing_topic:
    print("A topic is already configured.")
    if _prompt("Generate a brand-new private topic? (y/n)", "n").lower().startswith("y"):
      topic = generate_ntfy_topic()
    else:
      topic = existing_topic
  else:
    topic = generate_ntfy_topic()

  en = _prompt("Enable ntfy push alerts now? (y/n)", "y").lower().startswith("y")
  updated = save_ntfy_settings(cfg_path, topic=topic, enabled=en)
  server = str(updated["ntfy"].get("server_url") or "https://ntfy.sh").rstrip("/")
  print(f"Saved ntfy topic to {cfg_path} (enabled={en}).")
  print(f"Subscribe in the free ntfy app or open the QR view inside Sentry Mode:")
  print(f"  {server}/{topic}")

  if _prompt("Send a test ntfy push now? (y/n)", "y").lower().startswith("y"):
    saved = capture_frames(updated["capture"], mock=mock, reason="test", delta_text="setup")
    res = send_ntfy_alert(updated["ntfy"], saved, reason="test", mock=mock)
    print(f"Test result: {res}")
  return 0


def main() -> int:
  logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
  parser = argparse.ArgumentParser(description="Configure Sentry Mode alert channels")
  parser.add_argument("--data-dir", type=str, default=None, help="Override SENTRY_DATA_DIR")
  args = parser.parse_args()

  mock = is_mock_mode()
  data_dir = get_data_dir(mock=mock, override=args.data_dir)
  _, cfg_path = load_config(data_dir)

  print(f"Sentry Alert Setup ({cfg_path})")
  print("  1) Discord Webhook (recommended - free, instant inline photos)")
  print("  2) ntfy Push (auto-generated topic + in-UI QR code)")
  print("  3) Email (SMTP or Resend API)")
  choice = _prompt("Choose an option (1/2/3)", "1")

  if choice == "1":
    return _setup_discord(cfg_path, data_dir, mock)
  if choice == "2":
    return _setup_ntfy(cfg_path, data_dir, mock)
  if choice == "3":
    return setup_email.main()
  print(f"Invalid selection: {choice}")
  return 1


if __name__ == "__main__":
  raise SystemExit(main())
