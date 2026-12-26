"""Temporary, token-protected local web setup page for Email, Discord, and ntfy."""

from __future__ import annotations

import copy
import hmac
import html
import ipaddress
import json
import logging
import os
import secrets
import shutil
import socket
import socketserver
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from tools.sentry.config import (
  generate_ntfy_topic,
  update_config_atomic,
)

log = logging.getLogger("sentry.web_setup")

_SECRET_PLACEHOLDER = "Saved (leave blank to keep)"
_MAX_POST_BYTES = 65536
_SESSION_COOKIE_NAME = "sentry_session"


def _sanitize_filename(name: str) -> str:
  return "".join(ch for ch in str(name) if ch not in ('"', "\r", "\n", "\\"))


def _is_usable_ipv4(ip: str) -> bool:
  try:
    addr = ipaddress.IPv4Address(ip)
  except ipaddress.AddressValueError:
    return False
  return not (addr.is_loopback or addr.is_unspecified or addr.is_link_local)


def _detect_ip_from_ip_cmd() -> str | None:
  try:
    proc = subprocess.run(
      ["ip", "-4", "-o", "addr", "show", "up", "scope", "global"],
      capture_output=True,
      text=True,
      timeout=2.0,
      check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return None
  if proc.returncode != 0:
    return None

  candidates: list[tuple[int, str]] = []
  for raw_line in proc.stdout.splitlines():
    parts = raw_line.split()
    if len(parts) < 4 or parts[2] != "inet":
      continue
    iface = parts[1].split("@", 1)[0]
    ip = parts[3].split("/", 1)[0]
    if not _is_usable_ipv4(ip):
      continue
    if iface == "lo" or iface.startswith(("docker", "br-", "veth", "virbr")):
      continue
    if iface.startswith(("wlan", "wlp", "wl")):
      prio = 0
    elif iface.startswith(("eth", "en", "usb", "rndis")):
      prio = 1
    elif iface.startswith(("rmnet", "wwan", "ccmni", "ppp")):
      prio = 3
    else:
      prio = 2
    candidates.append((prio, ip))

  if not candidates:
    return None
  candidates.sort(key=lambda item: item[0])
  return candidates[0][1]


def _detect_lan_only_ip() -> str | None:
  """Return a usable IPv4 strictly from a Wi-Fi or wired LAN interface (never cellular/loopback)."""
  try:
    proc = subprocess.run(
      ["ip", "-4", "-o", "addr", "show", "up", "scope", "global"],
      capture_output=True,
      text=True,
      timeout=2.0,
      check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return None
  if proc.returncode != 0:
    return None

  candidates: list[tuple[int, str]] = []
  for raw_line in proc.stdout.splitlines():
    parts = raw_line.split()
    if len(parts) < 4 or parts[2] != "inet":
      continue
    iface = parts[1].split("@", 1)[0]
    ip = parts[3].split("/", 1)[0]
    if not _is_usable_ipv4(ip):
      continue
    if iface.startswith(("wlan", "wlp", "wl")):
      candidates.append((0, ip))
    elif iface.startswith(("eth", "en", "usb", "rndis")):
      candidates.append((1, ip))
  if not candidates:
    return None
  candidates.sort(key=lambda item: item[0])
  return candidates[0][1]


def _detect_lan_ip(mock: bool = False) -> str:
  del mock
  override = os.environ.get("SENTRY_SETUP_HOST", "").strip()
  if override:
    return override

  ip_from_cmd = _detect_ip_from_ip_cmd()
  if ip_from_cmd:
    return ip_from_cmd

  try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
      s.connect(("8.8.8.8", 80))
      ip = str(s.getsockname()[0])
      if _is_usable_ipv4(ip):
        return ip
  except OSError:
    pass

  try:
    for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
      ip = str(info[4][0])
      if _is_usable_ipv4(ip):
        return ip
  except OSError:
    pass

  return "127.0.0.1"


def _esc(val: Any) -> str:
  return html.escape(str(val or ""), quote=True)


def _render_setup_html(cfg: dict[str, Any], token: str, msg: str = "", is_err: bool = False) -> str:
  e_cfg = cfg.get("email", {})
  d_cfg = cfg.get("discord", {})
  n_cfg = cfg.get("ntfy", {})

  e_enabled = "checked" if e_cfg.get("enabled") else ""
  e_provider = str(e_cfg.get("provider") or "smtp").lower()
  e_host = str(e_cfg.get("smtp_host") or "smtp.gmail.com")
  e_port = int(e_cfg.get("smtp_port", 587))
  e_tls = "checked" if e_cfg.get("use_tls", True) else ""
  e_user = str(e_cfg.get("username") or "")
  e_from = str(e_cfg.get("from_addr") or "")
  e_to_raw = e_cfg.get("to_addrs", [])
  e_to = ", ".join(str(a) for a in e_to_raw) if isinstance(e_to_raw, list) else str(e_to_raw or "")
  e_pw_ph = _SECRET_PLACEHOLDER if str(e_cfg.get("password") or "") else "App Password or SMTP password"
  e_key_ph = _SECRET_PLACEHOLDER if str(e_cfg.get("api_key") or "") else "re_..."

  d_enabled = "checked" if d_cfg.get("enabled") else ""
  d_user = str(d_cfg.get("username") or "Zoompilot Sentry")
  d_url_ph = _SECRET_PLACEHOLDER if str(d_cfg.get("webhook_url") or "") else "https://discord.com/api/webhooks/..."

  n_enabled = "checked" if n_cfg.get("enabled") else ""
  n_server = str(n_cfg.get("server_url") or "https://ntfy.sh").rstrip("/")
  n_topic = str(n_cfg.get("topic") or "")
  n_sub_url = f"{n_server}/{n_topic}" if n_topic else ""

  v_cfg = cfg.get("voltage_guard", {})
  v_enabled = "checked" if v_cfg.get("enabled", True) else ""
  v_min = float(v_cfg.get("min_voltage_v", 12.8))
  v_sustain = int(float(v_cfg.get("sustain_sec", 120)))
  v_alert = "checked" if v_cfg.get("send_shutdown_alert", True) else ""

  m_cfg = cfg.get("motion", {})
  m_arm_delay = int(float(cfg.get("capture", {}).get("arming_delay_sec", 90)))
  m_arm_sound = "checked" if cfg.get("power_and_ui", {}).get("arming_sound", True) else ""
  m_athenad = "checked" if cfg.get("power_and_ui", {}).get("enable_athenad", False) else ""
  m_enabled = "checked" if m_cfg.get("enabled", True) else ""
  m_patrol = int(float(m_cfg.get("patrol_interval_sec", 30)))
  m_vigilant = int(float(m_cfg.get("vigilant_window_sec", 45)))
  m_drv_pct = float(m_cfg.get("driver_min_changed_pct", m_cfg.get("min_changed_pct", 1.0)))
  m_drv_pers = int(float(m_cfg.get("driver_persistence_frames", m_cfg.get("persistence_frames", 2))))
  m_road_pct = float(m_cfg.get("road_min_changed_pct", m_cfg.get("min_changed_pct", 6.0)))
  m_road_pers = int(float(m_cfg.get("road_persistence_frames", m_cfg.get("persistence_frames", 3))))
  m_cooldown = int(float(m_cfg.get("cooldown_sec", 30)))
  m_min_luma = int(float(m_cfg.get("min_luma", 12)))

  i_cfg = cfg.get("imu", {})
  i_accel = float(i_cfg.get("accel_delta_mps2", 0.6))
  i_tilt = float(i_cfg.get("tilt_delta_deg", 2.5))

  vid_cfg = cfg.get("video", {})
  vid_enabled = "checked" if vid_cfg.get("enabled", True) else ""
  vid_dur = int(float(vid_cfg.get("duration_sec", 10)))
  vid_fps = int(float(vid_cfg.get("fps", 8)))
  vid_cap = int(float(vid_cfg.get("max_daily_uploads", 25)))
  vid_hi = "checked" if vid_cfg.get("upload_on_high_priority", True) else ""
  vid_road = "checked" if vid_cfg.get("upload_on_road_motion", False) else ""

  cap_cfg = cfg.get("capture", {})
  cap_ret_days = int(float(cap_cfg.get("retention_days", 14)))
  cap_max_mb = int(float(cap_cfg.get("max_storage_mb", 1024)))
  ret_choices = [
    (0, "Off (size cap only)"),
    (3, "3 days"),
    (7, "7 days (1 week)"),
    (14, "14 days (2 weeks — recommended)"),
    (30, "30 days (1 month)"),
  ]
  if all(val != cap_ret_days for val, _ in ret_choices):
    ret_choices.append((cap_ret_days, f"{cap_ret_days} days (custom)"))
  ret_options_html = "".join(
    f'<option value="{val}" {"selected" if val == cap_ret_days else ""}>{_esc(lbl)}</option>'
    for val, lbl in ret_choices
  )

  media_rows = ""
  bulk_delete_html = ""
  delete_stops_json = "[]"
  out_dir_str = str(cfg.get("capture", {}).get("output_dir") or "").strip()
  if out_dir_str:
    from tools.sentry.capture import DELETE_RETENTION_STOPS, list_capture_events, select_events_to_delete
    all_events = list_capture_events(Path(out_dir_str).expanduser())
    events = all_events[:15]
    if all_events:
      total_ev = len(all_events)
      stops_payload = []
      for stop in DELETE_RETENTION_STOPS:
        matched = len(select_events_to_delete(all_events, stop.key))
        stops_payload.append({
          "key": stop.key,
          "label": stop.menu_label.capitalize(),
          "delCount": matched,
          "total": total_ev,
        })
      delete_stops_json = json.dumps(stops_payload).replace("</", "<\\/")
      max_idx = max(0, len(DELETE_RETENTION_STOPS) - 1)
      bulk_delete_html = (
        f'<form method="post" action="/delete/captures" onsubmit="return confirmDeleteCaptures()" '
        f'style="padding:12px;margin-bottom:12px;border-radius:10px;background:#0b0c0f;border:1px solid rgba(255,255,255,0.08);">'
        f'<input type="hidden" name="token" value="{_esc(token)}">'
        f'<input type="hidden" id="del_policy" name="policy" value="all">'
        f'<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-bottom:6px;">'
        f'<strong id="del_label" style="font-size:13px;color:#f3f4f6;">Delete all captures</strong>'
        f'<span id="del_summary" style="font-size:12px;color:#f59e0b;"></span>'
        f'</div>'
        f'<input id="del_slider" type="range" min="0" max="{max_idx}" step="1" value="0" oninput="updateDeleteSlider()" '
        f'style="width:100%;accent-color:#e53935;">'
        f'<div style="display:flex;justify-content:space-between;font-size:11px;color:#78808c;margin-top:2px;">'
        f'<span>Delete all</span><span>Keep 1 week</span><span>Keep 30d</span>'
        f'</div>'
        f'<div class="btns" style="margin-top:10px;">'
        f'<button id="del_btn" class="warn" type="submit">Delete All ({total_ev})</button>'
        f'</div>'
        f'</form>'
      )
    if events:
      cards = []
      for ev in events:
        title = ev.reason.replace("-", " ").upper()
        ts_label = f' <span style="color:#9ca3af;font-weight:400;font-size:12px;">{_esc(ev.timestamp_str)}</span>' if ev.timestamp_str else ""
        cam_rows = []
        for cam in ev.cameras:
          cam_badge = "Linked" if ev.is_linked(cam) else "Trigger"
          badge_bg = "#272b34" if ev.is_linked(cam) else "#1f3a2e"
          badge_fg = "#cbd5e1" if ev.is_linked(cam) else "#6ee7b7"
          links = []
          for kind, path in (("JPG", ev.photos.get(cam)), ("MP4", ev.videos.get(cam))):
            if path is None:
              continue
            try:
              sz = path.stat().st_size
              sz_txt = f"{sz / (1024 * 1024):.1f} MB" if sz >= 1024 * 1024 else f"{max(1, sz // 1024)} KB"
            except OSError:
              sz_txt = ""
            url = f"/media/{urllib.parse.quote(path.name)}"
            links.append(
              f'<a href="{_esc(url)}" target="_blank" rel="noopener" style="color:#e5e7eb;text-decoration:none;font-size:12px;margin-right:10px;white-space:nowrap;">'
              f'<strong style="color:#9ca3af;">[{kind}]</strong> {_esc(path.name)}'
              + (f' <span style="color:#9ca3af;">({_esc(sz_txt)})</span>' if sz_txt else "")
              + '</a>'
            )
          cam_rows.append(
            f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:4px 0;">'
            f'<span style="font-size:11px;padding:2px 6px;border-radius:4px;background:{badge_bg};color:{badge_fg};font-weight:600;">{_esc(cam_badge)}</span>'
            f'<span style="font-size:12px;color:#d1d5db;font-weight:600;min-width:74px;">{_esc(ev.camera_label(cam))}</span>'
            f'{"".join(links)}</div>'
          )
        cards.append(
          f'<div style="padding:10px 0;border-bottom:1px solid #22262e;">'
          f'<div style="font-size:13px;font-weight:600;color:#f3f4f6;margin-bottom:4px;">{_esc(title)}{ts_label}</div>'
          f'{"".join(cam_rows)}</div>'
        )
      media_rows = "".join(cards)
    else:
      media_rows = '<p class="hint">No captures or videos saved yet.</p>'

  banner = ""
  if msg:
    cls = "banner err" if is_err else "banner ok"
    banner = f'<div class="{cls}">{_esc(msg)}</div>'

  sel_resend = "selected" if e_provider == "resend" else ""
  sel_gmail = "selected" if (e_provider == "smtp" and "gmail" in e_host) else ""
  sel_icloud = "selected" if (e_provider == "smtp" and "mail.me.com" in e_host) else ""
  sel_outlook = "selected" if (e_provider == "smtp" and "office365" in e_host) else ""
  sel_custom = "selected" if not (sel_resend or sel_gmail or sel_icloud or sel_outlook) else ""

  ntfy_link_html = (
    f'<p class="hint">Subscribe URL: <a href="{_esc(n_sub_url)}" target="_blank" rel="noopener">{_esc(n_sub_url)}</a></p>'
    if n_sub_url
    else '<p class="hint">No topic yet — click Generate New Topic below.</p>'
  )

  return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>zoompilot | sentry setup</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: radial-gradient(900px 420px at 78% -40px, rgba(84,96,118,0.16), transparent 70%), #0d0e11;
    color: #f3f4f6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .topbar {{
    border-bottom: 1px solid rgba(255,255,255,0.08);
    background: rgba(13,14,17,0.88);
    backdrop-filter: blur(10px);
    position: sticky;
    top: 0;
    z-index: 10;
  }}
  .topbar-inner {{
    max-width: 620px;
    margin: 0 auto;
    padding: 13px 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; font-size: 15px; font-weight: 600; letter-spacing: 0.02em; }}
  .brand span.sep {{ color: rgba(255,255,255,0.28); font-weight: 400; }}
  .brand span.muted {{ color: #9ba3b0; font-weight: 500; }}
  .badge {{
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px;
    background: #16181d; border: 1px solid rgba(255,255,255,0.10);
    font-size: 12px; color: #c9d0dc;
  }}
  .dot {{ width: 7px; height: 7px; border-radius: 50%; background: #48c78e; display: inline-block; }}
  .wrap {{ max-width: 620px; margin: 0 auto; padding: 24px 18px 40px; }}
  .hero {{ margin-bottom: 22px; }}
  .hero h1 {{ font-size: 32px; font-weight: 700; letter-spacing: -0.02em; margin: 0 0 8px; line-height: 1.08; }}
  .sub {{ color: #9ba3b0; font-size: 14px; line-height: 1.5; margin: 0; }}
  .eyebrow {{
    font-size: 11px; font-weight: 600; letter-spacing: 0.10em;
    text-transform: uppercase; color: #78808c; margin: 0 0 8px;
  }}
  .card {{
    background: #121316;
    border: 1px solid rgba(255,255,255,0.08);
    border-radius: 14px;
    padding: 18px;
    margin-bottom: 14px;
  }}
  h2 {{ font-size: 18px; font-weight: 650; margin: 0 0 12px; color: #f3f4f6; letter-spacing: -0.01em; }}
  label {{ display: block; font-size: 12px; font-weight: 500; color: #9ba3b0; margin: 12px 0 5px; }}
  input[type=text], input[type=email], input[type=password], input[type=number], select {{
    width: 100%; padding: 10px 12px; border-radius: 10px;
    border: 1px solid rgba(255,255,255,0.10);
    background: #0b0c0f; color: #f3f4f6; font-size: 14px;
    outline: none;
  }}
  input:focus, select:focus {{ border-color: rgba(200,210,226,0.45); }}
  .row {{ display: flex; gap: 10px; }}
  .row > div {{ flex: 1; }}
  .chk {{ display: flex; align-items: center; gap: 9px; margin: 10px 0 4px; color: #dce3ee; font-size: 14px; }}
  .chk input {{ width: 17px; height: 17px; accent-color: #7c8594; }}
  .btns {{ display: flex; gap: 9px; margin-top: 16px; flex-wrap: wrap; }}
  button {{
    flex: 1; min-width: 126px; padding: 10px 18px; border-radius: 999px;
    font-size: 13.5px; font-weight: 600; cursor: pointer; color: #f6f8fa;
    background: linear-gradient(180deg, #6a7079 0%, #3e434b 100%);
    border: 1px solid rgba(255,255,255,0.18);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.22), 0 6px 18px rgba(0,0,0,0.35);
    transition: transform 0.08s ease, filter 0.12s ease;
  }}
  button:hover {{ filter: brightness(1.08); }}
  button:active {{ transform: translateY(1px); }}
  button.alt {{
    background: #17191f;
    border: 1px solid rgba(255,255,255,0.12);
    box-shadow: none;
    color: #d6dce6;
  }}
  button.warn {{
    background: linear-gradient(180deg, #8c242c 0%, #5c151b 100%);
    border: 1px solid rgba(226,86,96,0.45);
    box-shadow: inset 0 1px 0 rgba(255,200,205,0.18);
  }}
  .banner {{ padding: 11px 16px; border-radius: 12px; margin-bottom: 16px; font-size: 13.5px; font-weight: 600; }}
  .banner.ok {{ background: rgba(72,199,142,0.12); border: 1px solid rgba(72,199,142,0.45); color: #9cf0c8; }}
  .banner.err {{ background: rgba(204,52,62,0.14); border: 1px solid rgba(204,52,62,0.52); color: #ffb4b8; }}
  .hint {{ font-size: 12px; color: #8c95a3; margin: 10px 0 0; word-break: break-all; }}
  .hint a {{ color: #c9d4e6; text-decoration: underline; text-underline-offset: 2px; }}
  .hidden {{ display: none; }}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">
        <rect x="2" y="2" width="6" height="6" rx="1.6" fill="#d9dee6"/>
        <rect x="9" y="2" width="6" height="6" rx="1.6" fill="#3a5273"/>
        <rect x="16" y="2" width="6" height="6" rx="1.6" fill="#9e242c"/>
        <rect x="11" y="9" width="6" height="6" rx="1.6" fill="#8b929d"/>
        <rect x="2" y="16" width="6" height="6" rx="1.6" fill="#4f6f99"/>
        <rect x="9" y="16" width="6" height="6" rx="1.6" fill="#4a4e56"/>
        <rect x="16" y="16" width="6" height="6" rx="1.6" fill="#aeb4be"/>
      </svg>
      <span>zoompilot</span>
      <span class="sep">|</span>
      <span class="muted">sentry</span>
    </div>
    <span class="badge"><span class="dot"></span>local setup</span>
  </div>
</header>
<div class="wrap">
  <div class="hero">
    <h1>Sentry Mode Setup</h1>
    <p class="sub">Saved locally on your device. Secrets are write-only and never displayed back.</p>
  </div>
  {banner}
  <p class="eyebrow">Alert Channels</p>

  <div class="card">
    <p class="eyebrow">Email Alerts</p>
    <h2>Resend or SMTP</h2>
    <form method="post" action="/save/email">
      <input type="hidden" name="token" value="{_esc(token)}">
      <input type="hidden" id="provider" name="provider" value="{_esc(e_provider)}">
      <label class="chk"><input type="checkbox" name="enabled" value="1" {e_enabled}> Enable Email Alerts</label>
      <label for="preset">Provider Preset</label>
      <select id="preset" onchange="applyPreset()">
        <option value="resend" {sel_resend}>Resend (Free, Send-Only API Key)</option>
        <option value="gmail" {sel_gmail}>Gmail SMTP (requires App Password)</option>
        <option value="icloud" {sel_icloud}>iCloud SMTP (requires App-Specific Password)</option>
        <option value="outlook" {sel_outlook}>Outlook / Microsoft 365 SMTP</option>
        <option value="custom" {sel_custom}>Custom SMTP</option>
      </select>
      <label for="to_addrs">Recipient Email(s) (comma-separated)</label>
      <input id="to_addrs" name="to_addrs" type="text" value="{_esc(e_to)}" placeholder="you@gmail.com">
      <label for="from_addr">From Address</label>
      <input id="from_addr" name="from_addr" type="text" value="{_esc(e_from)}" placeholder="onboarding@resend.dev or you@gmail.com">

      <div id="resend_fields">
        <label for="api_key">Resend API Key</label>
        <input id="api_key" name="api_key" type="password" placeholder="{_esc(e_key_ph)}" autocomplete="off">
      </div>

      <div id="smtp_fields">
        <div class="row">
          <div>
            <label for="smtp_host">SMTP Host</label>
            <input id="smtp_host" name="smtp_host" type="text" value="{_esc(e_host)}">
          </div>
          <div style="max-width:110px">
            <label for="smtp_port">Port</label>
            <input id="smtp_port" name="smtp_port" type="number" value="{e_port}">
          </div>
        </div>
        <label class="chk"><input id="use_tls" type="checkbox" name="use_tls" value="1" {e_tls}> Use STARTTLS</label>
        <label for="username">SMTP Username</label>
        <input id="username" name="username" type="text" value="{_esc(e_user)}" placeholder="you@gmail.com">
        <label for="password">SMTP Password / App Password</label>
        <input id="password" name="password" type="password" placeholder="{_esc(e_pw_ph)}" autocomplete="off">
      </div>

      <div class="btns">
        <button type="submit">Save Email</button>
        <button class="alt" type="submit" formaction="/test/email">Send Test Email</button>
      </div>
    </form>
  </div>

  <div class="card">
    <p class="eyebrow">Discord Webhook</p>
    <h2>Free, Instant Photos</h2>
    <form method="post" action="/save/discord">
      <input type="hidden" name="token" value="{_esc(token)}">
      <label class="chk"><input type="checkbox" name="enabled" value="1" {d_enabled}> Enable Discord Alerts</label>
      <label for="webhook_url">Webhook URL</label>
      <input id="webhook_url" name="webhook_url" type="password" placeholder="{_esc(d_url_ph)}" autocomplete="off">
      <label for="d_user">Display Name</label>
      <input id="d_user" name="username" type="text" value="{_esc(d_user)}">
      <div class="btns">
        <button type="submit">Save Discord</button>
        <button class="alt" type="submit" formaction="/test/discord">Send Test Discord</button>
      </div>
    </form>
  </div>

  <div class="card">
    <p class="eyebrow">ntfy Push</p>
    <h2>Zero-Account Phone Alerts</h2>
    <form method="post" action="/save/ntfy">
      <input type="hidden" name="token" value="{_esc(token)}">
      <label class="chk"><input type="checkbox" name="enabled" value="1" {n_enabled}> Enable ntfy Push</label>
      <label for="n_server">Server URL</label>
      <input id="n_server" name="server_url" type="text" value="{_esc(n_server)}">
      {ntfy_link_html}
      <div class="btns">
        <button type="submit">Save ntfy</button>
        <button class="warn" type="submit" name="rotate" value="1">Generate New Topic</button>
        <button class="alt" type="submit" formaction="/test/ntfy">Send Test Push</button>
      </div>
    </form>
  </div>

  <p class="eyebrow">Power Protection</p>
  <div class="card">
    <p class="eyebrow">Voltage Guard</p>
    <h2>Auto-Shutdown</h2>
    <form method="post" action="/save/voltage">
      <input type="hidden" name="token" value="{_esc(token)}">
      <label class="chk"><input type="checkbox" name="enabled" value="1" {v_enabled}> Enable Low-Voltage Auto-Shutdown</label>
      <div class="row">
        <div>
          <label for="min_voltage_v">Cutoff Voltage (V)</label>
          <input id="min_voltage_v" name="min_voltage_v" type="number" step="0.1" min="6.0" max="16.0" value="{v_min:.1f}">
        </div>
        <div>
          <label for="sustain_sec">Sustain (seconds)</label>
          <input id="sustain_sec" name="sustain_sec" type="number" min="10" max="3600" value="{v_sustain}">
        </div>
      </div>
      <label class="chk"><input type="checkbox" name="send_shutdown_alert" value="1" {v_alert}> Send alert before shutting down</label>
      <p class="hint">Comma 4 reads supply voltage from its internal Panda. USB-C bench power (&lt; 6V) is ignored.</p>
      <div class="btns">
        <button type="submit">Save Voltage Guard</button>
      </div>
    </form>
  </div>

  <p class="eyebrow">Detection</p>
  <div class="card">
    <p class="eyebrow">Duty-Cycled Cameras</p>
    <h2>Camera Motion Detection</h2>
    <form method="post" action="/save/motion">
      <input type="hidden" name="token" value="{_esc(token)}">
      <label class="chk"><input type="checkbox" name="enabled" value="1" {m_enabled}> Enable camera motion detection</label>
      <div>
        <label for="arming_delay_sec">Arming countdown (sec)</label>
        <input id="arming_delay_sec" name="arming_delay_sec" type="number" min="0" max="300" value="{m_arm_delay}">
      </div>
      <label class="chk"><input type="checkbox" name="arming_sound" value="1" {m_arm_sound}> Play chime when Sentry arms</label>
      <label class="chk"><input type="checkbox" name="enable_athenad" value="1" {m_athenad}> Enable athenad (comma prime remote SSH &amp; connect online while armed, +~0.2W)</label>
      <div class="row">
        <div>
          <label for="patrol_interval_sec">Patrol interval (sec)</label>
          <input id="patrol_interval_sec" name="patrol_interval_sec" type="number" min="10" max="600" value="{m_patrol}">
        </div>
        <div>
          <label for="vigilant_window_sec">Vigilant window (sec)</label>
          <input id="vigilant_window_sec" name="vigilant_window_sec" type="number" min="0" max="300" value="{m_vigilant}">
        </div>
      </div>
      <div class="row">
        <div>
          <label for="driver_min_changed_pct">Cabin (driver) threshold (%)</label>
          <input id="driver_min_changed_pct" name="driver_min_changed_pct" type="number" step="0.5" min="0.5" max="40" value="{m_drv_pct:.1f}">
        </div>
        <div>
          <label for="driver_persistence_frames">Cabin persistence (frames)</label>
          <input id="driver_persistence_frames" name="driver_persistence_frames" type="number" min="1" max="5" value="{m_drv_pers}">
        </div>
      </div>
      <div class="row">
        <div>
          <label for="road_min_changed_pct">Road (exterior) threshold (%)</label>
          <input id="road_min_changed_pct" name="road_min_changed_pct" type="number" step="0.5" min="0.5" max="40" value="{m_road_pct:.1f}">
        </div>
        <div>
          <label for="road_persistence_frames">Road persistence (frames)</label>
          <input id="road_persistence_frames" name="road_persistence_frames" type="number" min="1" max="5" value="{m_road_pers}">
        </div>
      </div>
      <div class="row">
        <div>
          <label for="cooldown_sec">Cooldown (sec)</label>
          <input id="cooldown_sec" name="cooldown_sec" type="number" min="5" max="600" value="{m_cooldown}">
        </div>
        <div>
          <label for="min_luma">Dark-frame min brightness (0-100)</label>
          <input id="min_luma" name="min_luma" type="number" min="0" max="100" value="{m_min_luma}">
        </div>
      </div>
      <p class="hint">Cabin motion stays sensitive to detect interior intrusion fast; road motion requires larger, sustained change to ignore passersby.</p>
      <div class="btns">
        <button type="submit">Save Motion Detection</button>
      </div>
    </form>
  </div>

  <div class="card">
    <p class="eyebrow">Accelerometer</p>
    <h2>IMU Sensitivity</h2>
    <form method="post" action="/save/imu">
      <input type="hidden" name="token" value="{_esc(token)}">
      <div class="row">
        <div>
          <label for="accel_delta_mps2">Bump threshold (m/s&sup2;)</label>
          <input id="accel_delta_mps2" name="accel_delta_mps2" type="number" step="0.1" min="0.2" max="5.0" value="{i_accel:.1f}">
        </div>
        <div>
          <label for="tilt_delta_deg">Tilt / tow threshold (deg)</label>
          <input id="tilt_delta_deg" name="tilt_delta_deg" type="number" step="0.1" min="0.5" max="30.0" value="{i_tilt:.1f}">
        </div>
      </div>
      <p class="hint">Lower values trigger more easily on light taps or door openings. Higher values reduce wind/traffic false alerts.</p>
      <div class="btns">
        <button type="submit">Save IMU Sensitivity</button>
      </div>
    </form>
  </div>

  <p class="eyebrow">Media &amp; Clips</p>
  <div class="card">
    <p class="eyebrow">comma prime Friendly</p>
    <h2>Event Video Clips</h2>
    <form method="post" action="/save/video">
      <input type="hidden" name="token" value="{_esc(token)}">
      <label class="chk"><input type="checkbox" name="enabled" value="1" {vid_enabled}> Record short MP4 clips on triggers</label>
      <div class="row">
        <div>
          <label for="duration_sec">Clip length (sec)</label>
          <input id="duration_sec" name="duration_sec" type="number" min="5" max="30" value="{vid_dur}">
        </div>
        <div>
          <label for="fps">FPS</label>
          <input id="fps" name="fps" type="number" min="4" max="15" value="{vid_fps}">
        </div>
      </div>
      <div>
        <label for="max_daily_uploads">Daily LTE video upload cap (clips/day)</label>
        <input id="max_daily_uploads" name="max_daily_uploads" type="number" min="0" max="100" value="{vid_cap}">
      </div>
      <label class="chk"><input type="checkbox" name="upload_on_high_priority" value="1" {vid_hi}> Upload MP4 on bump / tilt / cabin-motion</label>
      <label class="chk"><input type="checkbox" name="upload_on_road_motion" value="1" {vid_road}> Upload MP4 on road-motion (uses more LTE data)</label>
      <p class="hint">Instant JPEG always uploads first. High-priority clips (~0.8 MB at 640&times;360 8 FPS) upload over LTE up to your daily cap; road-motion clips stay local by default.</p>
      <div class="btns">
        <button type="submit">Save Video Settings</button>
      </div>
    </form>
  </div>

  <div class="card">
    <p class="eyebrow">Auto-Cleanup</p>
    <h2>Storage &amp; Auto-Retention</h2>
    <form method="post" action="/save/storage">
      <input type="hidden" name="token" value="{_esc(token)}">
      <div class="row">
        <div>
          <label for="retention_days">Auto-delete older than</label>
          <select id="retention_days" name="retention_days">
            {ret_options_html}
          </select>
        </div>
        <div>
          <label for="max_storage_mb">Storage cap (MB)</label>
          <input id="max_storage_mb" name="max_storage_mb" type="number" min="50" max="10240" step="50" value="{cap_max_mb}">
        </div>
      </div>
      <p class="hint">Automatically removes events older than the selected window on startup and hourly, while keeping total capture storage under the MB cap.</p>
      <div class="btns">
        <button type="submit">Save Storage &amp; Retention</button>
      </div>
    </form>
  </div>

  <div class="card">
    <p class="eyebrow">Wi-Fi Download</p>
    <h2>Saved Captures &amp; Videos</h2>
    {bulk_delete_html}
    {media_rows}
  </div>
</div>
<script>
function applyPreset() {{
  var p = document.getElementById('preset').value;
  var prov = document.getElementById('provider');
  var host = document.getElementById('smtp_host');
  var port = document.getElementById('smtp_port');
  var tls = document.getElementById('use_tls');
  var from = document.getElementById('from_addr');
  if (p === 'resend') {{
    prov.value = 'resend';
    if (!from.value) from.value = 'onboarding@resend.dev';
  }} else {{
    prov.value = 'smtp';
    if (p === 'gmail') {{ host.value = 'smtp.gmail.com'; port.value = 587; tls.checked = true; }}
    if (p === 'icloud') {{ host.value = 'smtp.mail.me.com'; port.value = 587; tls.checked = true; }}
    if (p === 'outlook') {{ host.value = 'smtp.office365.com'; port.value = 587; tls.checked = true; }}
  }}
  var isResend = (prov.value === 'resend');
  document.getElementById('resend_fields').className = isResend ? '' : 'hidden';
  document.getElementById('smtp_fields').className = isResend ? 'hidden' : '';
}}
applyPreset();
var DELETE_STOPS = {delete_stops_json};
function updateDeleteSlider() {{
  var slider = document.getElementById('del_slider');
  if (!slider || !DELETE_STOPS.length) return;
  var idx = Math.max(0, Math.min(DELETE_STOPS.length - 1, parseInt(slider.value || '0', 10)));
  var st = DELETE_STOPS[idx];
  var keep = Math.max(0, st.total - st.delCount);
  document.getElementById('del_policy').value = st.key;
  document.getElementById('del_label').textContent = st.label;
  var sum = document.getElementById('del_summary');
  var btn = document.getElementById('del_btn');
  if (st.delCount > 0) {{
    sum.textContent = 'Removes ' + st.delCount + ' of ' + st.total + ' (keeps ' + keep + ')';
    sum.style.color = '#f59e0b';
    btn.disabled = false;
    btn.style.opacity = '1';
    var noun = st.delCount === 1 ? 'event' : 'events';
    btn.textContent = (st.key === 'all' ? 'Delete All (' + st.delCount + ')' : 'Delete ' + st.delCount + ' ' + noun);
  }} else {{
    sum.textContent = 'Nothing older to delete (keeps all ' + st.total + ')';
    sum.style.color = '#8c95a3';
    btn.disabled = true;
    btn.style.opacity = '0.45';
    btn.textContent = 'No Matching Events';
  }}
}}
function confirmDeleteCaptures() {{
  var slider = document.getElementById('del_slider');
  if (!slider || !DELETE_STOPS.length) return false;
  var idx = Math.max(0, Math.min(DELETE_STOPS.length - 1, parseInt(slider.value || '0', 10)));
  var st = DELETE_STOPS[idx];
  if (st.delCount <= 0) return false;
  return confirm(st.label + '? This will permanently delete ' + st.delCount + ' of ' + st.total + ' event(s).');
}}
updateDeleteSlider();
</script>
</body>
</html>
"""


class _FastThreadingHTTPServer(ThreadingHTTPServer):
  """ThreadingHTTPServer that skips blocking socket.getfqdn() reverse-DNS lookup on bind."""

  allow_reuse_address = True

  def server_bind(self) -> None:
    socketserver.TCPServer.server_bind(self)
    host, port = self.server_address[:2]
    self.server_name = str(host)
    self.server_port = int(port)


class SetupWebServer:
  """Token-protected local HTTP server for configuring Sentry alerts from a phone or browser."""

  def __init__(
    self,
    cfg_path: Path,
    get_cfg: Callable[[], dict[str, Any]],
    on_cfg_updated: Callable[[dict[str, Any]], None],
    on_test_channel: Callable[[str], dict[str, Any]],
    mock: bool,
    port: int = 8765,
    on_captures_changed: Callable[[int], None] | None = None,
    on_stopped: Callable[[], None] | None = None,
    idle_timeout_sec: float = 900.0,
    max_auth_failures: int = 10,
    auth_window_sec: float = 60.0,
  ):
    self.cfg_path = cfg_path
    self.get_cfg = get_cfg
    self.on_cfg_updated = on_cfg_updated
    self.on_test_channel = on_test_channel
    self.mock = mock
    self.requested_port = int(port)
    self.on_captures_changed = on_captures_changed
    self.on_stopped = on_stopped
    self.idle_timeout_sec = max(0.0, float(idle_timeout_sec))
    self.max_auth_failures = max(1, int(max_auth_failures))
    self.auth_window_sec = max(1.0, float(auth_window_sec))

    self.token = ""
    self._session_cookie = ""
    self.port = 0
    self.host_ip = ""
    self._server: ThreadingHTTPServer | None = None
    self._handler_cls: type[BaseHTTPRequestHandler] | None = None
    self._thread: threading.Thread | None = None
    self._lan_watch_thread: threading.Thread | None = None
    self._idle_timer_stop = threading.Event()
    self._idle_thread: threading.Thread | None = None
    self._stop_lock = threading.Lock()
    self._last_request_at = 0.0
    self._auth_lock = threading.Lock()
    self._auth_failures: dict[str, list[float]] = {}

  @property
  def is_running(self) -> bool:
    return self._server is not None

  @property
  def display_url(self) -> str:
    return f"http://{self.host_ip}:{self.port}"

  @property
  def full_url(self) -> str:
    return f"http://{self.host_ip}:{self.port}/?k={self.token}"

  def _valid_token(self, provided: str) -> bool:
    return bool(self.token) and bool(provided) and hmac.compare_digest(provided, self.token)

  def _valid_session_cookie(self, cookie_header: str | None) -> bool:
    if not cookie_header or not self._session_cookie:
      return False
    jar = SimpleCookie()
    try:
      jar.load(cookie_header)
    except Exception:
      return False
    morsel = jar.get(_SESSION_COOKIE_NAME)
    if morsel is None:
      return False
    return hmac.compare_digest(morsel.value, self._session_cookie)

  def _is_rate_limited(self, client_ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - self.auth_window_sec
    with self._auth_lock:
      recent = [ts for ts in self._auth_failures.get(client_ip, []) if ts >= cutoff]
      if recent:
        self._auth_failures[client_ip] = recent
      else:
        self._auth_failures.pop(client_ip, None)
      return len(recent) >= self.max_auth_failures

  def _record_auth_failure(self, client_ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - self.auth_window_sec
    with self._auth_lock:
      recent = [ts for ts in self._auth_failures.get(client_ip, []) if ts >= cutoff]
      recent.append(now)
      self._auth_failures[client_ip] = recent
      return len(recent) >= self.max_auth_failures

  def _touch_activity(self) -> None:
    self._last_request_at = time.monotonic()

  def _idle_watchdog(self) -> None:
    while not self._idle_timer_stop.wait(1.0):
      if self.idle_timeout_sec <= 0.0 or self._server is None:
        continue
      if (time.monotonic() - self._last_request_at) >= self.idle_timeout_sec:
        log.info("Phone setup server idle timeout (%.0fs); stopping", self.idle_timeout_sec)
        self.stop()
        return

  def _save_email(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    def _mutate(cfg: dict[str, Any]) -> None:
      e_cfg = cfg["email"]
      provider = (form.get("provider", ["smtp"])[0] or "smtp").strip().lower()
      e_cfg["provider"] = provider if provider in ("smtp", "resend") else "smtp"
      e_cfg["enabled"] = form.get("enabled", [""])[0] == "1"
      to_raw = form.get("to_addrs", [""])[0]
      e_cfg["to_addrs"] = [a.strip() for a in to_raw.split(",") if a.strip()]
      e_cfg["from_addr"] = form.get("from_addr", [""])[0].strip()

      if e_cfg["provider"] == "resend":
        api_key = form.get("api_key", [""])[0].strip()
        if api_key:
          e_cfg["api_key"] = api_key
      else:
        e_cfg["smtp_host"] = form.get("smtp_host", ["smtp.gmail.com"])[0].strip()
        try:
          port_val = int(form.get("smtp_port", ["587"])[0])
        except ValueError:
          port_val = -1
        e_cfg["smtp_port"] = port_val
        e_cfg["use_tls"] = form.get("use_tls", [""])[0] == "1"
        e_cfg["username"] = form.get("username", [""])[0].strip()
        pw = form.get("password", [""])[0]
        if pw:
          e_cfg["password"] = pw

    provider = (form.get("provider", ["smtp"])[0] or "smtp").strip().lower()
    if provider != "resend":
      try:
        parsed_port = int(form.get("smtp_port", ["587"])[0])
      except ValueError:
        return "Invalid SMTP port (must be 1-65535).", True
      if not (1 <= parsed_port <= 65535):
        return "Invalid SMTP port (must be 1-65535).", True

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    return "Email settings saved.", False

  def _save_discord(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    from tools.sentry.discord_notifier import is_valid_discord_webhook_url

    url = form.get("webhook_url", [""])[0].strip()
    if url and not is_valid_discord_webhook_url(url):
      return "Invalid Discord webhook URL (must be https://discord.com/api/webhooks/...).", True

    def _mutate(cfg: dict[str, Any]) -> None:
      d_cfg = cfg["discord"]
      d_cfg["enabled"] = form.get("enabled", [""])[0] == "1"
      d_cfg["username"] = (form.get("username", ["Zoompilot Sentry"])[0] or "Zoompilot Sentry").strip()
      if url:
        d_cfg["webhook_url"] = url

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    return "Discord settings saved.", False

  def _save_ntfy(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    from tools.sentry.notifier import is_valid_ntfy_server_url

    server = (form.get("server_url", ["https://ntfy.sh"])[0] or "https://ntfy.sh").strip().rstrip("/")
    if not is_valid_ntfy_server_url(server):
      return "Invalid ntfy server URL (HTTPS required for remote servers).", True
    rotated = False

    def _mutate(cfg: dict[str, Any]) -> None:
      nonlocal rotated
      n_cfg = cfg["ntfy"]
      n_cfg["enabled"] = form.get("enabled", [""])[0] == "1"
      n_cfg["server_url"] = server
      if form.get("rotate", [""])[0] == "1" or not str(n_cfg.get("topic") or "").strip():
        n_cfg["topic"] = generate_ntfy_topic()
        rotated = True

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    msg = "Generated new ntfy topic and saved." if rotated else "ntfy settings saved."
    return msg, False

  def _save_voltage(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    def _mutate(cfg: dict[str, Any]) -> None:
      v_cfg = cfg["voltage_guard"]
      v_cfg["enabled"] = form.get("enabled", [""])[0] == "1"
      v_cfg["send_shutdown_alert"] = form.get("send_shutdown_alert", [""])[0] == "1"
      try:
        v_cfg["min_voltage_v"] = round(max(6.0, min(16.0, float(form.get("min_voltage_v", ["12.8"])[0]))), 2)
      except ValueError:
        pass
      try:
        v_cfg["sustain_sec"] = max(10, min(3600, int(float(form.get("sustain_sec", ["120"])[0]))))
      except ValueError:
        pass

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    v_cfg = cfg["voltage_guard"]
    return f"Voltage guard saved ({v_cfg['min_voltage_v']:.1f}V for {v_cfg['sustain_sec']}s).", False

  def _save_motion(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    def _mutate(cfg: dict[str, Any]) -> None:
      m_cfg = cfg["motion"]
      m_cfg["enabled"] = form.get("enabled", [""])[0] == "1"
      if "arming_delay_sec" in form:
        try:
          cfg["capture"]["arming_delay_sec"] = max(0, min(300, int(float(form["arming_delay_sec"][0]))))
        except ValueError:
          pass
        cfg.setdefault("power_and_ui", {})["arming_sound"] = form.get("arming_sound", [""])[0] == "1"
        cfg.setdefault("power_and_ui", {})["enable_athenad"] = form.get("enable_athenad", [""])[0] == "1"
      try:
        m_cfg["patrol_interval_sec"] = max(10, min(600, int(float(form.get("patrol_interval_sec", ["30"])[0]))))
      except ValueError:
        pass
      try:
        m_cfg["vigilant_window_sec"] = max(0, min(300, int(float(form.get("vigilant_window_sec", ["45"])[0]))))
      except ValueError:
        pass
      if "driver_min_changed_pct" in form:
        try:
          m_cfg["driver_min_changed_pct"] = round(max(0.5, min(40.0, float(form["driver_min_changed_pct"][0]))), 1)
        except ValueError:
          pass
      if "driver_persistence_frames" in form:
        try:
          m_cfg["driver_persistence_frames"] = max(1, min(5, int(float(form["driver_persistence_frames"][0]))))
        except ValueError:
          pass
      if "road_min_changed_pct" in form:
        try:
          m_cfg["road_min_changed_pct"] = round(max(0.5, min(40.0, float(form["road_min_changed_pct"][0]))), 1)
        except ValueError:
          pass
      if "road_persistence_frames" in form:
        try:
          m_cfg["road_persistence_frames"] = max(1, min(5, int(float(form["road_persistence_frames"][0]))))
        except ValueError:
          pass
      if "min_changed_pct" in form:
        try:
          m_cfg["min_changed_pct"] = round(max(0.5, min(40.0, float(form["min_changed_pct"][0]))), 1)
        except ValueError:
          pass
      try:
        m_cfg["cooldown_sec"] = max(5, min(600, int(float(form.get("cooldown_sec", ["30"])[0]))))
      except ValueError:
        pass
      try:
        m_cfg["min_luma"] = max(0, min(100, int(float(form.get("min_luma", ["12"])[0]))))
      except ValueError:
        pass

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    m_cfg = cfg["motion"]
    return (
      f"Motion detection saved (patrol {m_cfg['patrol_interval_sec']}s, "
      f"cabin {m_cfg['driver_min_changed_pct']:.1f}%/{m_cfg['driver_persistence_frames']}f, "
      f"road {m_cfg['road_min_changed_pct']:.1f}%/{m_cfg['road_persistence_frames']}f)."
    ), False

  def _save_imu(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    def _mutate(cfg: dict[str, Any]) -> None:
      i_cfg = cfg["imu"]
      try:
        i_cfg["accel_delta_mps2"] = round(max(0.2, min(5.0, float(form.get("accel_delta_mps2", ["0.6"])[0]))), 2)
      except ValueError:
        pass
      try:
        i_cfg["tilt_delta_deg"] = round(max(0.5, min(30.0, float(form.get("tilt_delta_deg", ["2.5"])[0]))), 2)
      except ValueError:
        pass

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    i_cfg = cfg["imu"]
    return f"IMU sensitivity saved (bump {i_cfg['accel_delta_mps2']:.1f} m/s^2, tilt {i_cfg['tilt_delta_deg']:.1f} deg).", False

  def _save_video(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    def _mutate(cfg: dict[str, Any]) -> None:
      v_cfg = cfg["video"]
      v_cfg["enabled"] = form.get("enabled", [""])[0] == "1"
      v_cfg["upload_on_high_priority"] = form.get("upload_on_high_priority", [""])[0] == "1"
      v_cfg["upload_on_road_motion"] = form.get("upload_on_road_motion", [""])[0] == "1"
      try:
        v_cfg["duration_sec"] = max(5, min(30, int(float(form.get("duration_sec", ["10"])[0]))))
      except ValueError:
        pass
      try:
        v_cfg["fps"] = max(4, min(15, int(float(form.get("fps", ["8"])[0]))))
      except ValueError:
        pass
      try:
        v_cfg["max_daily_uploads"] = max(0, min(100, int(float(form.get("max_daily_uploads", ["25"])[0]))))
      except ValueError:
        pass

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    v_cfg = cfg["video"]
    return f"Video settings saved ({v_cfg['duration_sec']}s @ {v_cfg['fps']}fps, cap {v_cfg['max_daily_uploads']}/day).", False

  def _save_storage(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    def _mutate(cfg: dict[str, Any]) -> None:
      c_cfg = cfg["capture"]
      try:
        c_cfg["retention_days"] = max(0, min(365, int(float(form.get("retention_days", ["14"])[0]))))
      except ValueError:
        pass
      try:
        c_cfg["max_storage_mb"] = max(50, min(10240, int(float(form.get("max_storage_mb", ["1024"])[0]))))
      except ValueError:
        pass

    cfg = update_config_atomic(self.cfg_path, _mutate)
    self.on_cfg_updated(cfg)
    c_cfg = cfg["capture"]
    days = int(c_cfg["retention_days"])
    ret_txt = "auto-delete OFF" if days == 0 else f"auto-delete after {days}d"
    return f"Storage settings saved ({ret_txt}, cap {c_cfg['max_storage_mb']} MB).", False

  def _delete_captures(self, form: dict[str, list[str]]) -> tuple[str, bool]:
    from tools.sentry.capture import DELETE_RETENTION_STOPS, count_capture_events, delete_capture_events

    policy = (form.get("policy", [""])[0] or "").strip().lower()
    valid_keys = {s.key for s in DELETE_RETENTION_STOPS}
    if policy not in valid_keys:
      return "Invalid delete policy.", True
    out_dir_str = str(self.get_cfg().get("capture", {}).get("output_dir") or "").strip()
    if not out_dir_str:
      return "Capture directory not configured.", True
    out_dir = Path(out_dir_str).expanduser()
    deleted_events, deleted_files = delete_capture_events(out_dir, policy)
    if self.on_captures_changed is not None:
      self.on_captures_changed(count_capture_events(out_dir))
    if deleted_events > 0:
      return f"Deleted {deleted_events} event(s) ({deleted_files} file(s)).", False
    return "No captures matched that filter.", False

  def _run_test(self, channel: str) -> tuple[str, bool]:
    res = self.on_test_channel(channel)
    if res.get("sent"):
      return f"Test {channel} alert sent!", False
    if res.get("dry_run"):
      return f"Test {channel}: dry-run (enable & complete fields first).", True
    return f"Test {channel} failed ({res.get('error') or res.get('status_code') or 'unknown'}).", True

  def start(self) -> tuple[str, str]:
    if self._server is not None:
      return self.full_url, self.display_url

    self.token = secrets.token_urlsafe(16)
    self._session_cookie = secrets.token_urlsafe(24)
    self.host_ip = _detect_lan_ip(self.mock)
    self._last_request_at = time.monotonic()
    self._idle_timer_stop.clear()
    with self._auth_lock:
      self._auth_failures.clear()
    owner = self

    class _Handler(BaseHTTPRequestHandler):
      def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Suppress default request logging so ?k=<token> never hits logs.
        return

      def _client_ip(self) -> str:
        return str(self.client_address[0]) if self.client_address else "unknown"

      def _cookie_header_value(self) -> str:
        return f"{_SESSION_COOKIE_NAME}={owner._session_cookie}; HttpOnly; SameSite=Strict; Path=/"

      def _send_html(self, code: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

      def _redirect_location(self, location: str, set_cookie: bool = False) -> None:
        self.send_response(303)
        if set_cookie:
          self.send_header("Set-Cookie", self._cookie_header_value())
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

      def _redirect(self, msg: str, is_err: bool, set_cookie: bool = False) -> None:
        params = urllib.parse.urlencode({"msg": msg, "err": "1" if is_err else "0"})
        self._redirect_location(f"/?{params}", set_cookie=set_cookie)

      def do_GET(self) -> None:  # noqa: N802
        client_ip = self._client_ip()
        if owner._is_rate_limited(client_ip):
          self._send_html(429, "<h1>429 Too Many Requests</h1><p>Too many invalid attempts.</p>")
          return

        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        has_cookie = owner._valid_session_cookie(self.headers.get("Cookie"))
        provided = qs.get("k", [""])[0]
        has_query_token = bool(provided) and owner._valid_token(provided)

        if not has_cookie and not has_query_token:
          limited = owner._record_auth_failure(client_ip)
          if limited:
            self._send_html(429, "<h1>429 Too Many Requests</h1><p>Too many invalid attempts.</p>")
          else:
            self._send_html(403, "<h1>403 Forbidden</h1><p>Invalid or missing setup token.</p>")
          return

        owner._touch_activity()

        if parsed.path.startswith("/media/"):
          raw_name = urllib.parse.unquote(parsed.path[len("/media/"):])
          if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
            self._send_html(400, "<h1>400 Bad Request</h1>")
            return
          out_dir_str = str(owner.get_cfg().get("capture", {}).get("output_dir") or "").strip()
          if not out_dir_str:
            self._send_html(404, "<h1>404 Not Found</h1>")
            return
          base_dir = Path(out_dir_str).expanduser().resolve()
          target = (base_dir / raw_name).resolve()
          if target.parent != base_dir or not target.is_file() or target.suffix.lower() not in (".jpg", ".jpeg", ".mp4"):
            self._send_html(404, "<h1>404 Not Found</h1>")
            return
          mime = "video/mp4" if target.suffix.lower() == ".mp4" else "image/jpeg"
          try:
            file_size = target.stat().st_size
            safe_name = _sanitize_filename(target.name)
            with target.open("rb") as f:
              self.send_response(200)
              self.send_header("Content-Type", mime)
              self.send_header("Content-Length", str(file_size))
              self.send_header("Content-Disposition", f'inline; filename="{safe_name}"')
              self.send_header("Cache-Control", "no-store")
              self.send_header("X-Frame-Options", "DENY")
              self.send_header("X-Content-Type-Options", "nosniff")
              self.end_headers()
              shutil.copyfileobj(f, self.wfile, length=65536)
          except (BrokenPipeError, ConnectionResetError):
            pass
          except OSError:
            self._send_html(404, "<h1>404 Not Found</h1>")
          return

        # Exchange initial QR query token once for an HttpOnly SameSite=Strict cookie and strip ?k=.
        if has_query_token and not has_cookie:
          clean_qs = {k: v for k, v in qs.items() if k != "k"}
          loc = f"/?{urllib.parse.urlencode(clean_qs, doseq=True)}" if clean_qs else "/"
          self._redirect_location(loc, set_cookie=True)
          return

        msg = qs.get("msg", [""])[0]
        is_err = qs.get("err", ["0"])[0] == "1"
        self._send_html(200, _render_setup_html(owner.get_cfg(), owner.token, msg=msg, is_err=is_err))

      def do_POST(self) -> None:  # noqa: N802
        client_ip = self._client_ip()
        if owner._is_rate_limited(client_ip):
          self._send_html(429, "<h1>429 Too Many Requests</h1><p>Too many invalid attempts.</p>")
          return

        raw_len = self.headers.get("Content-Length", "0")
        try:
          length = int(str(raw_len).strip() or "0")
        except ValueError:
          self._send_html(400, "<h1>400 Bad Request</h1><p>Invalid Content-Length.</p>")
          return
        if length < 0:
          self._send_html(400, "<h1>400 Bad Request</h1><p>Negative Content-Length.</p>")
          return
        if length > _MAX_POST_BYTES:
          self._send_html(413, "<h1>413 Payload Too Large</h1>")
          return

        raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
        form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
        origin_hdr = (self.headers.get("Origin") or "").strip()
        if origin_hdr:
          host_hdr = (self.headers.get("Host") or "").strip().lower()
          origin_netloc = urllib.parse.urlparse(origin_hdr).netloc.lower()
          if not host_hdr or origin_netloc != host_hdr:
            self._send_html(403, "<h1>403 Forbidden</h1><p>Cross-origin POST rejected.</p>")
            return
        has_cookie = owner._valid_session_cookie(self.headers.get("Cookie"))
        provided = form.get("token", [""])[0]
        has_form_token = bool(provided) and owner._valid_token(provided)
        if not has_form_token:
          limited = owner._record_auth_failure(client_ip)
          if limited:
            self._send_html(429, "<h1>429 Too Many Requests</h1><p>Too many invalid attempts.</p>")
          else:
            self._send_html(403, "<h1>403 Forbidden</h1><p>Invalid or missing CSRF token.</p>")
          return

        owner._touch_activity()
        path = urllib.parse.urlparse(self.path).path
        try:
          if path == "/save/email":
            msg, is_err = owner._save_email(form)
          elif path == "/save/discord":
            msg, is_err = owner._save_discord(form)
          elif path == "/save/ntfy":
            msg, is_err = owner._save_ntfy(form)
          elif path == "/save/voltage":
            msg, is_err = owner._save_voltage(form)
          elif path == "/save/motion":
            msg, is_err = owner._save_motion(form)
          elif path == "/save/imu":
            msg, is_err = owner._save_imu(form)
          elif path == "/save/video":
            msg, is_err = owner._save_video(form)
          elif path == "/save/storage":
            msg, is_err = owner._save_storage(form)
          elif path == "/test/email":
            owner._save_email(form)
            msg, is_err = owner._run_test("email")
          elif path == "/test/discord":
            owner._save_discord(form)
            msg, is_err = owner._run_test("discord")
          elif path == "/test/ntfy":
            owner._save_ntfy(form)
            msg, is_err = owner._run_test("ntfy")
          elif path == "/delete/captures":
            msg, is_err = owner._delete_captures(form)
          else:
            self._send_html(404, "<h1>404 Not Found</h1>")
            return
        except Exception as exc:
          log.warning("Web setup POST %s failed: %s", path, exc.__class__.__name__)
          msg, is_err = f"Error: {exc.__class__.__name__}", True

        self._redirect(msg, is_err, set_cookie=(has_form_token and not has_cookie))

    bind_host = self.host_ip if self.host_ip and self.host_ip != "0.0.0.0" else "127.0.0.1"
    server: ThreadingHTTPServer | None = None
    for cand_host, cand_port in (
      (bind_host, self.requested_port),
      (bind_host, 0),
      ("127.0.0.1", self.requested_port),
      ("127.0.0.1", 0),
    ):
      try:
        server = _FastThreadingHTTPServer((cand_host, cand_port), _Handler)
        self.host_ip = cand_host
        break
      except OSError:
        continue
    if server is None:
      raise OSError("Could not bind phone setup HTTP server")

    server.daemon_threads = True
    self._handler_cls = _Handler
    self._server = server
    self.port = int(server.server_address[1])
    self._thread = threading.Thread(
      target=server.serve_forever,
      kwargs={"poll_interval": 0.1},
      name="sentry-web-setup",
      daemon=True,
    )
    self._thread.start()
    if self.idle_timeout_sec > 0.0:
      self._idle_thread = threading.Thread(target=self._idle_watchdog, name="sentry-web-idle", daemon=True)
      self._idle_thread.start()
    if not self.mock and _detect_lan_only_ip() != self.host_ip:
      self._lan_watch_thread = threading.Thread(target=self._watch_lan_ip, name="sentry-web-lan", daemon=True)
      self._lan_watch_thread.start()
    log.info("Phone setup server started at %s", self.display_url)
    return self.full_url, self.display_url

  def _watch_lan_ip(self, max_wait_sec: float = 15.0) -> None:
    deadline = time.monotonic() + max_wait_sec
    while not self._idle_timer_stop.wait(0.5):
      if self._server is None or time.monotonic() >= deadline:
        return
      lan_ip = _detect_lan_only_ip()
      if lan_ip and lan_ip != self.host_ip:
        if self.rebind_to_host(lan_ip):
          log.info("Phone setup server re-bound to LAN interface %s", self.display_url)
          return

  def rebind_to_host(self, new_host: str) -> bool:
    """Re-bind the running HTTP server to a newly acquired LAN IP while preserving token/session."""
    with self._stop_lock:
      old_server = self._server
      old_thread = self._thread
      handler_cls = self._handler_cls
      if old_server is None or handler_cls is None:
        return False
      if not _is_usable_ipv4(new_host) or new_host == self.host_ip:
        return False
      new_server: ThreadingHTTPServer | None = None
      for cand_port in (self.requested_port, 0):
        try:
          new_server = _FastThreadingHTTPServer((new_host, cand_port), handler_cls)
          break
        except OSError:
          continue
      if new_server is None:
        return False
      new_server.daemon_threads = True
      new_thread = threading.Thread(
        target=new_server.serve_forever,
        kwargs={"poll_interval": 0.1},
        name="sentry-web-setup",
        daemon=True,
      )
      self._server = new_server
      self._thread = new_thread
      self.host_ip = new_host
      self.port = int(new_server.server_address[1])
      new_thread.start()
    try:
      old_server.shutdown()
    except Exception:
      pass
    try:
      old_server.server_close()
    except Exception:
      pass
    if old_thread is not None and old_thread is not threading.current_thread():
      old_thread.join(timeout=1.5)
    return True

  def stop(self) -> None:
    self._idle_timer_stop.set()
    with self._stop_lock:
      server = self._server
      thread = self._thread
      idle_thread = self._idle_thread
      lan_thread = self._lan_watch_thread
      was_running = server is not None
      self._server = None
      self._thread = None
      self._idle_thread = None
      self._lan_watch_thread = None
    if server is not None:
      try:
        server.shutdown()
      except Exception:
        pass
      try:
        server.server_close()
      except Exception:
        pass
    if thread is not None and thread is not threading.current_thread():
      thread.join(timeout=2.0)
    if idle_thread is not None and idle_thread is not threading.current_thread():
      idle_thread.join(timeout=1.5)
    if lan_thread is not None and lan_thread is not threading.current_thread():
      lan_thread.join(timeout=1.5)
    self.token = ""
    self._session_cookie = ""
    if was_running:
      log.info("Phone setup server stopped")
      if self.on_stopped is not None:
        try:
          self.on_stopped()
        except Exception as exc:
          log.warning("Phone setup on_stopped callback failed: %s", exc)
