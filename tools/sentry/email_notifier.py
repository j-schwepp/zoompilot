"""Automatic email alert sender (SMTP default + Resend HTTP API) with secret redaction."""

from __future__ import annotations

import base64
import json
import logging
import smtplib
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from tools.sentry.config import redact_email

log = logging.getLogger("sentry.email")

RESEND_API_URL = "https://api.resend.com/emails"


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


def _select_attachments(email_cfg: dict[str, Any], captured_files: dict[str, Path]) -> list[Path]:
  existing = [p for p in captured_files.values() if isinstance(p, Path) and p.is_file()]
  if not existing:
    return []
  if email_cfg.get("attach_all_cameras", True):
    return existing
  return [existing[0]]


def _build_subject_and_body(
  reason: str,
  delta_text: str,
  is_heartbeat: bool,
  heartbeat_failed: bool,
  failure_detail: str,
  attachments: list[Path],
) -> tuple[str, str]:
  ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
  att_names = ", ".join(p.name for p in attachments) if attachments else "none"

  if reason == "test":
    subject = "[Sentry] Test Notification"
    body = (
      "Zoompilot Sentry Mode test notification.\n"
      f"Time: {ts_str}\n"
      f"Attachments: {att_names}\n"
    )
    return subject, body

  if is_heartbeat and heartbeat_failed:
    subject = "[Sentry] FAILED HEARTBEAT"
    detail = failure_detail or "heartbeat check failed"
    body = (
      "Zoompilot Sentry Mode reported a FAILED HEARTBEAT.\n"
      f"Time: {ts_str}\n"
      f"Reason: {detail}\n"
      f"Attachments: {att_names}\n"
    )
    return subject, body

  if is_heartbeat:
    subject = "[Sentry] Heartbeat"
    body = (
      "Zoompilot Sentry Mode periodic heartbeat.\n"
      f"Time: {ts_str}\n"
      f"Attachments: {att_names}\n"
    )
    return subject, body

  suffix = f" ({delta_text})" if delta_text else ""
  subject = f"[Sentry] {reason.upper()} Alert"
  body = (
    f"Zoompilot Sentry Mode detected a {reason.upper()} event{suffix}.\n"
    f"Time: {ts_str}\n"
    f"Attachments: {att_names}\n"
  )
  return subject, body


def _send_via_smtp(email_cfg: dict[str, Any], recipients: list[str], subject: str, body: str, attachments: list[Path]) -> None:
  host = str(email_cfg.get("smtp_host") or "").strip()
  port = int(email_cfg.get("smtp_port", 587))
  use_tls = bool(email_cfg.get("use_tls", True))
  username = str(email_cfg.get("username") or "").strip()
  password = str(email_cfg.get("password") or "")
  from_addr = str(email_cfg.get("from_addr") or username).strip()
  timeout_sec = float(email_cfg.get("timeout_sec", 15))

  msg = EmailMessage()
  msg["From"] = from_addr
  msg["To"] = ", ".join(recipients)
  msg["Subject"] = subject
  msg.set_content(body)

  for path in attachments:
    if path.suffix.lower() == ".mp4":
      maintype, subtype = "video", "mp4"
    else:
      maintype, subtype = "image", "jpeg"
    msg.add_attachment(
      path.read_bytes(),
      maintype=maintype,
      subtype=subtype,
      filename=path.name,
    )

  if port == 465:
    with smtplib.SMTP_SSL(host, port, timeout=timeout_sec) as server:
      server.login(username, password)
      server.send_message(msg)
  else:
    with smtplib.SMTP(host, port, timeout=timeout_sec) as server:
      server.ehlo()
      if use_tls:
        server.starttls()
        server.ehlo()
      server.login(username, password)
      server.send_message(msg)


def _send_via_resend(email_cfg: dict[str, Any], recipients: list[str], subject: str, body: str, attachments: list[Path]) -> int:
  api_key = str(email_cfg.get("api_key") or "").strip()
  from_addr = str(email_cfg.get("from_addr") or "").strip()
  timeout_sec = float(email_cfg.get("timeout_sec", 15))

  encoded_attachments = [
    {
      "filename": p.name,
      "content": base64.b64encode(p.read_bytes()).decode("ascii"),
    }
    for p in attachments
  ]
  payload: dict[str, Any] = {
    "from": from_addr,
    "to": recipients,
    "subject": subject,
    "text": body,
  }
  if encoded_attachments:
    payload["attachments"] = encoded_attachments

  headers = {
    "Authorization": f"Bearer {api_key}",
    "Content-Type": "application/json",
  }

  try:
    import requests  # type: ignore[import-not-found]
    resp = requests.post(RESEND_API_URL, json=payload, headers=headers, timeout=timeout_sec)
    if not (200 <= resp.status_code < 300):
      raise RuntimeError(f"Resend HTTP {resp.status_code}")
    return int(resp.status_code)
  except ImportError:
    req = urllib.request.Request(
      RESEND_API_URL,
      data=json.dumps(payload).encode("utf-8"),
      headers=headers,
      method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
      code = int(getattr(resp, "status", 200))
      if not (200 <= code < 300):
        raise RuntimeError(f"Resend HTTP {code}")
      return code


def send_email_alert(
  email_cfg: dict[str, Any],
  captured_files: dict[str, Path],
  reason: str,
  delta_text: str = "",
  is_heartbeat: bool = False,
  heartbeat_failed: bool = False,
  failure_detail: str = "",
  mock: bool = False,
) -> dict[str, Any]:
  """Send email notification if policy and config allow; otherwise log redacted dry-run."""
  if not should_send_email(email_cfg, is_heartbeat=is_heartbeat, heartbeat_failed=heartbeat_failed):
    return {"sent": False, "skipped": True, "dry_run": False, "reason": "policy_skip"}

  provider = str(email_cfg.get("provider") or "smtp").strip().lower()
  recipients = _normalize_recipients(email_cfg.get("to_addrs"))
  attachments = _select_attachments(email_cfg, captured_files)
  subject, body = _build_subject_and_body(
    reason=reason,
    delta_text=delta_text,
    is_heartbeat=is_heartbeat,
    heartbeat_failed=heartbeat_failed,
    failure_detail=failure_detail,
    attachments=attachments,
  )

  safe_to = [redact_email(r) for r in recipients]
  safe_from = redact_email(str(email_cfg.get("from_addr") or ""))

  if not email_cfg.get("enabled") or not is_email_configured(email_cfg):
    log.info(
      "email dry-run (%s): provider=%s from=%s to=%s subject=%r attachments=%d",
      "mock" if mock else "disabled_or_unconfigured",
      provider,
      safe_from,
      safe_to,
      subject,
      len(attachments),
    )
    return {"sent": False, "dry_run": True, "reason": "disabled_or_unconfigured"}

  try:
    if provider == "resend":
      code = _send_via_resend(email_cfg, recipients, subject, body, attachments)
      log.info("email sent (resend): to=%s subject=%r status=%d attachments=%d", safe_to, subject, code, len(attachments))
      return {"sent": True, "dry_run": False, "provider": "resend", "status_code": code}
    if provider == "smtp":
      _send_via_smtp(email_cfg, recipients, subject, body, attachments)
      log.info("email sent (smtp): to=%s subject=%r attachments=%d", safe_to, subject, len(attachments))
      return {"sent": True, "dry_run": False, "provider": "smtp"}
    log.warning("email skipped: unsupported provider=%r", provider)
    return {"sent": False, "dry_run": False, "retryable": False, "error": f"unsupported_provider:{provider}"}
  except (smtplib.SMTPException, urllib.error.URLError, OSError, RuntimeError) as exc:
    log.warning("email send failed (%s): to=%s error=%s", provider, safe_to, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": True, "error": exc.__class__.__name__}
  except Exception as exc:
    log.warning("email send failed (%s): to=%s error=%s", provider, safe_to, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": True, "error": exc.__class__.__name__}
