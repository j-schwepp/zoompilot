"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Automatic email alert sender (SMTP default + Resend HTTP API) with secret redaction.
"""

from __future__ import annotations

import base64
import email.policy
import email.utils
import html
import logging
import re
import smtplib
import socket
import ssl
import time
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import requests  # type: ignore[import-not-found]

from tools.sentry.capture import primary_camera_for_reason
from tools.sentry.config import redact_email

log = logging.getLogger("sentry.email")

RESEND_API_URL = "https://api.resend.com/emails"
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
_VIDEO_SUFFIXES = {".mp4"}
_EMAIL_TOKEN_RE = re.compile(r"\S+@\S+")


def _safe_error_detail(exc: BaseException) -> str:
  raw = str(exc or "").strip()
  if not raw:
    return ""
  first_line = raw.splitlines()[0].strip()[:120]
  return _EMAIL_TOKEN_RE.sub("<redacted>", first_line)


def _is_timeout_error(exc: BaseException) -> bool:
  return isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in str(exc).lower()


def _normalize_recipients(raw: Any) -> list[str]:
  if isinstance(raw, str):
    return [a.strip() for a in raw.split(",") if a.strip()]
  if isinstance(raw, list):
    return [str(a).strip() for a in raw if str(a).strip()]
  return []


def should_send_email(email_cfg: dict[str, Any], is_heartbeat: bool, heartbeat_failed: bool) -> bool:
  """Policy: always send on alerts/tests; on heartbeat send only per config."""
  if not is_heartbeat:
    return True
  if heartbeat_failed:
    return bool(email_cfg.get("send_on_failed_heartbeat", True))
  return bool(email_cfg.get("send_on_heartbeat", False))


def has_transport_credentials(email_cfg: dict[str, Any]) -> bool:
  """Return True if sender transport credentials exist (ignoring recipient/enabled)."""
  provider = str(email_cfg.get("provider") or "smtp").strip().lower()
  if provider == "resend":
    return bool(str(email_cfg.get("api_key") or "").strip() and str(email_cfg.get("from_addr") or "").strip())
  return bool(
    str(email_cfg.get("smtp_host") or "").strip()
    and str(email_cfg.get("username") or "").strip()
    and str(email_cfg.get("password") or "").strip()
  )


def is_email_configured(email_cfg: dict[str, Any]) -> bool:
  """Return True when recipients and provider credentials are both configured."""
  recipients = _normalize_recipients(email_cfg.get("to_addrs"))
  return bool(recipients) and has_transport_credentials(email_cfg)


def _camera_display_name(cam_key: str) -> str:
  key = str(cam_key or "").strip().lower()
  if key == "front":
    return "Front Camera"
  if key == "driver":
    return "Cabin Camera"
  if key == "latest":
    return "Latest Capture"
  return key.replace("_", " ").replace("-", " ").title() or "Camera"


def _split_media(email_cfg: dict[str, Any], captured_files: dict[str, Path]) -> tuple[list[tuple[str, Path]], list[Path]]:
  """Split captured_files into inline images [(cam_key, path)] and video attachment paths."""
  images: list[tuple[str, Path]] = []
  videos: list[Path] = []
  for cam_key, path in captured_files.items():
    if not isinstance(path, Path) or not path.is_file():
      continue
    suffix = path.suffix.lower()
    if suffix in _VIDEO_SUFFIXES:
      videos.append(path)
    elif suffix in _IMAGE_SUFFIXES:
      images.append((cam_key, path))
    else:
      images.append((cam_key, path))

  if not email_cfg.get("attach_all_cameras", True) and len(images) > 1:
    if videos:
      video_stems = {v.stem for v in videos}
      matched = [item for item in images if item[1].stem in video_stems]
      images = matched if matched else [images[0]]
    else:
      images = [images[0]]

  return images, videos


def _build_email_content(
  reason: str,
  delta_text: str,
  is_heartbeat: bool,
  heartbeat_failed: bool,
  failure_detail: str,
  images: list[tuple[str, Path]],
  videos: list[Path],
  note: str = "",
) -> tuple[str, str, str, list[tuple[str, str, Path]]]:
  """Build (subject, plain_text_body, html_body, inline_images[(cid, label, path)])."""
  ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
  ordered_images = list(images)
  primary_cam = ""
  if len(ordered_images) > 1:
    primary_cam = primary_camera_for_reason(reason, [cam for cam, _ in ordered_images])
    ordered_images.sort(key=lambda item: (0 if item[0] == primary_cam else 1))

  inline_images: list[tuple[str, str, Path]] = []
  for idx, (cam_key, path) in enumerate(ordered_images):
    base_label = _camera_display_name(cam_key)
    label = f"{base_label} (Linked Event)" if (primary_cam and cam_key != primary_cam) else base_label
    inline_images.append((f"sentry-img-{idx}@zoompilot.local", label, path))
  img_names = ", ".join(path.name for _, _, path in inline_images) if inline_images else "none"
  vid_names = ", ".join(path.name for path in videos) if videos else "none"

  if reason == "test":
    subject = "[Sentry] Test Notification"
    headline = "Sentry Mode Test Notification"
    summary = "Zoompilot Sentry Mode test notification."
    detail_line = ""
  elif is_heartbeat and heartbeat_failed:
    subject = "[Sentry] FAILED HEARTBEAT"
    headline = "Sentry Mode Failed Heartbeat"
    summary = "Zoompilot Sentry Mode reported a FAILED HEARTBEAT."
    detail_line = failure_detail or "heartbeat check failed"
  elif is_heartbeat:
    subject = "[Sentry] Heartbeat"
    headline = "Sentry Mode Heartbeat"
    summary = "Zoompilot Sentry Mode periodic heartbeat."
    detail_line = ""
  else:
    suffix = f" ({delta_text})" if delta_text else ""
    subject = f"[Sentry] {reason.upper()} Alert"
    headline = f"{reason.upper()} Alert"
    summary = f"Zoompilot Sentry Mode detected a {reason.upper()} event{suffix}."
    detail_line = ""

  text_lines = [summary, f"Time: {ts_str}"]
  if detail_line:
    text_lines.append(f"Reason: {detail_line}")
  clean_note = str(note or "").strip()
  if clean_note:
    text_lines.append(f"Note: {clean_note}")
  if inline_images:
    text_lines.append(f"Photos: {img_names}")
  if videos:
    text_lines.append(f"Video Attachments: {vid_names}")
  if not inline_images and not videos:
    text_lines.append("Attachments: none")
  text_body = "\n".join(text_lines) + "\n"

  html_parts = [
    '<!doctype html><html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#111827;background:#ffffff;margin:0;padding:16px;">',
    f'<h2 style="margin:0 0 8px 0;font-size:18px;">{html.escape(headline)}</h2>',
    f'<p style="margin:0 0 6px 0;font-size:14px;">{html.escape(summary)}</p>',
    f'<p style="margin:0 0 12px 0;font-size:13px;color:#4b5563;"><strong>Time:</strong> {html.escape(ts_str)}</p>',
  ]
  if detail_line:
    html_parts.append(
      f'<p style="margin:0 0 12px 0;font-size:13px;color:#b91c1c;"><strong>Reason:</strong> {html.escape(detail_line)}</p>'
    )
  if clean_note:
    html_parts.append(
      f'<p style="margin:0 0 10px 0;font-size:13px;color:#6b7280;">{html.escape(clean_note)}</p>'
    )
  for cid, label, path in inline_images:
    esc_label = html.escape(label)
    esc_name = html.escape(path.name)
    html_parts.append(
      '<div style="margin:12px 0;">'
      f'<div style="font-size:12px;font-weight:600;color:#374151;margin-bottom:4px;">{esc_label} '
      f'<span style="font-weight:400;color:#6b7280;">({esc_name})</span></div>'
      f'<img src="cid:{cid}" alt="{esc_label}" style="max-width:100%;height:auto;border-radius:8px;display:block;" />'
      '</div>'
    )
  if videos:
    esc_vids = html.escape(vid_names)
    html_parts.append(
      f'<p style="margin:14px 0 0 0;font-size:13px;color:#374151;"><strong>Attached video:</strong> {esc_vids}</p>'
    )
  html_parts.append("</body></html>")
  html_body = "".join(html_parts)

  return subject, text_body, html_body, inline_images


def _send_via_smtp(
  email_cfg: dict[str, Any],
  recipients: list[str],
  subject: str,
  text_body: str,
  html_body: str,
  inline_images: list[tuple[str, str, Path]],
  videos: list[Path],
) -> None:
  host = str(email_cfg.get("smtp_host") or "").strip()
  port = int(email_cfg.get("smtp_port", 587))
  use_tls = bool(email_cfg.get("use_tls", True))
  username = str(email_cfg.get("username") or "").strip()
  password = str(email_cfg.get("password") or "")
  from_addr = str(email_cfg.get("from_addr") or username).strip()
  timeout_sec = float(email_cfg.get("timeout_sec", 90))
  effective_timeout = max(timeout_sec, 240.0) if videos else timeout_sec

  msg = EmailMessage()
  msg["From"] = from_addr
  msg["To"] = ", ".join(recipients)
  msg["Subject"] = subject
  msg.set_content(text_body)
  msg.add_alternative(html_body, subtype="html")
  html_part = msg.get_payload()[-1]

  for cid, _label, img_path in inline_images:
    subtype = "png" if img_path.suffix.lower() == ".png" else "jpeg"
    html_part.add_related(
      img_path.read_bytes(),
      maintype="image",
      subtype=subtype,
      disposition="inline",
      cid=f"<{cid}>",
      filename=img_path.name,
    )

  for vid_path in videos:
    msg.add_attachment(
      vid_path.read_bytes(),
      maintype="video",
      subtype="mp4",
      filename=vid_path.name,
    )

  # Pre-serialize MIME bytes before opening the SMTP socket so slow embedded CPUs don't idle-timeout the connection.
  raw_msg = msg.as_bytes(policy=email.policy.SMTP)
  envelope_from = email.utils.parseaddr(from_addr)[1] or from_addr
  envelope_to = [email.utils.parseaddr(r)[1] or r for r in recipients]

  ctx = ssl.create_default_context()
  if port == 465:
    with smtplib.SMTP_SSL(host, port, timeout=effective_timeout, context=ctx) as server:
      server.login(username, password)
      server.sendmail(envelope_from, envelope_to, raw_msg)
  else:
    with smtplib.SMTP(host, port, timeout=effective_timeout) as server:
      server.ehlo()
      if use_tls:
        server.starttls(context=ctx)
        server.ehlo()
      server.login(username, password)
      server.sendmail(envelope_from, envelope_to, raw_msg)


def _send_via_resend(
  email_cfg: dict[str, Any],
  recipients: list[str],
  subject: str,
  text_body: str,
  html_body: str,
  inline_images: list[tuple[str, str, Path]],
  videos: list[Path],
) -> int:
  api_key = str(email_cfg.get("api_key") or "").strip()
  from_addr = str(email_cfg.get("from_addr") or "").strip()
  timeout_sec = float(email_cfg.get("timeout_sec", 90))
  effective_timeout = max(timeout_sec, 240.0) if videos else timeout_sec

  encoded_attachments: list[dict[str, str]] = [
    {
      "filename": img_path.name,
      "content": base64.b64encode(img_path.read_bytes()).decode("ascii"),
      "content_id": cid,
    }
    for cid, _label, img_path in inline_images
  ]
  encoded_attachments.extend(
    {
      "filename": vid_path.name,
      "content": base64.b64encode(vid_path.read_bytes()).decode("ascii"),
    }
    for vid_path in videos
  )
  payload: dict[str, Any] = {
    "from": from_addr,
    "to": recipients,
    "subject": subject,
    "text": text_body,
    "html": html_body,
  }
  if encoded_attachments:
    payload["attachments"] = encoded_attachments

  headers = {
    "Authorization": f"Bearer {api_key}",
    "Content-Type": "application/json",
  }

  resp = requests.post(RESEND_API_URL, json=payload, headers=headers, timeout=effective_timeout)
  if not (200 <= resp.status_code < 300):
    raise RuntimeError(f"Resend HTTP {resp.status_code}")
  return int(resp.status_code)


def send_email_alert(
  email_cfg: dict[str, Any],
  captured_files: dict[str, Path],
  reason: str,
  delta_text: str = "",
  is_heartbeat: bool = False,
  heartbeat_failed: bool = False,
  failure_detail: str = "",
  note: str = "",
  mock: bool = False,
) -> dict[str, Any]:
  """Send email notification if policy and config allow; otherwise log redacted dry-run."""
  if not should_send_email(email_cfg, is_heartbeat=is_heartbeat, heartbeat_failed=heartbeat_failed):
    return {"sent": False, "skipped": True, "dry_run": False, "reason": "policy_skip"}

  provider = str(email_cfg.get("provider") or "smtp").strip().lower()
  recipients = _normalize_recipients(email_cfg.get("to_addrs"))
  images, videos = _split_media(email_cfg, captured_files)
  subject, text_body, html_body, inline_images = _build_email_content(
    reason=reason,
    delta_text=delta_text,
    is_heartbeat=is_heartbeat,
    heartbeat_failed=heartbeat_failed,
    failure_detail=failure_detail,
    images=images,
    videos=videos,
    note=note,
  )

  safe_to = [redact_email(r) for r in recipients]
  safe_from = redact_email(str(email_cfg.get("from_addr") or ""))

  if not email_cfg.get("enabled") or not is_email_configured(email_cfg):
    log.info(
      "email dry-run (%s): provider=%s from=%s to=%s subject=%r inline_images=%d videos=%d",
      "mock" if mock else "disabled_or_unconfigured",
      provider,
      safe_from,
      safe_to,
      subject,
      len(inline_images),
      len(videos),
    )
    return {"sent": False, "dry_run": True, "reason": "disabled_or_unconfigured"}

  try:
    if provider == "resend":
      code = _send_via_resend(email_cfg, recipients, subject, text_body, html_body, inline_images, videos)
      log.info(
        "email sent (resend): to=%s subject=%r status=%d inline_images=%d videos=%d",
        safe_to, subject, code, len(inline_images), len(videos),
      )
      return {"sent": True, "dry_run": False, "provider": "resend", "status_code": code}
    if provider == "smtp":
      _send_via_smtp(email_cfg, recipients, subject, text_body, html_body, inline_images, videos)
      log.info(
        "email sent (smtp): to=%s subject=%r inline_images=%d videos=%d",
        safe_to, subject, len(inline_images), len(videos),
      )
      return {"sent": True, "dry_run": False, "provider": "smtp"}
    log.warning("email skipped: unsupported provider=%r", provider)
    return {"sent": False, "dry_run": False, "retryable": False, "error": f"unsupported_provider:{provider}"}
  except FileNotFoundError as exc:
    log.warning("email attachment missing (%s): to=%s error=%s", provider, safe_to, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": False, "error": "attachment_missing"}
  except (smtplib.SMTPAuthenticationError, ValueError) as exc:
    log.warning("email non-retryable failure (%s): to=%s error=%s", provider, safe_to, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": False, "error": exc.__class__.__name__}
  except (smtplib.SMTPException, requests.RequestException, OSError, RuntimeError) as exc:
    detail = _safe_error_detail(exc)
    if detail:
      log.warning("email send failed (%s): to=%s error=%s (%s)", provider, safe_to, exc.__class__.__name__, detail)
    else:
      log.warning("email send failed (%s): to=%s error=%s", provider, safe_to, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": True, "timed_out": _is_timeout_error(exc), "error": exc.__class__.__name__}
  except Exception as exc:
    detail = _safe_error_detail(exc)
    if detail:
      log.warning("email send failed (%s): to=%s error=%s (%s)", provider, safe_to, exc.__class__.__name__, detail)
    else:
      log.warning("email send failed (%s): to=%s error=%s", provider, safe_to, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": True, "timed_out": _is_timeout_error(exc), "error": exc.__class__.__name__}
