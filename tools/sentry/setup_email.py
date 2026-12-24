#!/usr/bin/env python3
"""Interactive CLI helper to configure Sentry Mode email alerts in config.json."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)

from tools.sentry.config import load_config, redact_email, write_config_atomic
from tools.sentry.email_notifier import send_email_alert
from tools.sentry.env import get_data_dir, is_mock_mode


def _prompt(label: str, default: str = "") -> str:
  suffix = f" [{default}]" if default else ""
  val = input(f"{label}{suffix}: ").strip()
  return val if val else default


def main() -> int:
  logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
  parser = argparse.ArgumentParser(description="Configure Sentry Mode email notifications")
  parser.add_argument("--data-dir", type=str, default=None, help="Override SENTRY_DATA_DIR")
  args = parser.parse_args()

  mock = is_mock_mode()
  data_dir = get_data_dir(mock=mock, override=args.data_dir)
  cfg, cfg_path = load_config(data_dir)
  email_cfg = cfg["email"]

  print(f"Configuring email in {cfg_path} (kept outside git, chmod 600).")
  provider = _prompt("Provider (smtp/resend)", str(email_cfg.get("provider") or "smtp")).lower()
  if provider not in ("smtp", "resend"):
    print(f"Unsupported provider '{provider}'; defaulting to 'smtp'.")
    provider = "smtp"
  email_cfg["provider"] = provider

  if provider == "smtp":
    email_cfg["smtp_host"] = _prompt("SMTP host", str(email_cfg.get("smtp_host") or "smtp.gmail.com"))
    email_cfg["smtp_port"] = int(_prompt("SMTP port", str(email_cfg.get("smtp_port") or 587)))
    tls_raw = _prompt("Use STARTTLS? (y/n)", "y" if email_cfg.get("use_tls", True) else "n").lower()
    email_cfg["use_tls"] = tls_raw.startswith("y")
    email_cfg["username"] = _prompt("SMTP username / sender email", str(email_cfg.get("username") or ""))
    new_pw = getpass.getpass("SMTP password / App Password (leave blank to keep current): ")
    if new_pw:
      email_cfg["password"] = new_pw
    email_cfg["from_addr"] = _prompt("From address", str(email_cfg.get("from_addr") or email_cfg["username"]))
  else:
    new_key = getpass.getpass("Resend API key (leave blank to keep current): ")
    if new_key:
      email_cfg["api_key"] = new_key
    email_cfg["from_addr"] = _prompt("Verified From address", str(email_cfg.get("from_addr") or ""))

  current_to = ", ".join(str(a) for a in email_cfg.get("to_addrs", []))
  to_raw = _prompt("Recipient email(s), comma-separated", current_to)
  email_cfg["to_addrs"] = [a.strip() for a in to_raw.split(",") if a.strip()]

  enable_raw = _prompt("Enable email notifications now? (y/n)", "y").lower()
  email_cfg["enabled"] = enable_raw.startswith("y")

  write_config_atomic(cfg_path, cfg)
  print(f"Saved email config to {cfg_path} (to={[redact_email(a) for a in email_cfg['to_addrs']]}, enabled={email_cfg['enabled']}).")

  test_raw = _prompt("Send a test email now? (y/n)", "y").lower()
  if test_raw.startswith("y"):
    res = send_email_alert(email_cfg, {}, reason="test", mock=mock)
    print(f"Test result: {res}")

  return 0


if __name__ == "__main__":
  raise SystemExit(main())
