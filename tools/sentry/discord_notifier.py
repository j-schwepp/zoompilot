"""Discord Webhook alert sender with multipart JPEG attachments and secret redaction."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from tools.sentry.config import redact_webhook_url

log = logging.getLogger("sentry.discord")

_ALLOWED_DISCORD_HOSTS = frozenset({"discord.com", "discordapp.com"})


def is_valid_discord_webhook_url(url: str) -> bool:
  """Require HTTPS and an official Discord webhook domain/path to prevent secret leaks and SSRF."""
  try:
    parsed = urllib.parse.urlparse(str(url or "").strip())
  except ValueError:
    return False
  host = (parsed.hostname or "").lower()
  return (
    parsed.scheme.lower() == "https"
    and host in _ALLOWED_DISCORD_HOSTS
    and parsed.path.startswith("/api/webhooks/")
  )


def should_send_discord(discord_cfg: dict[str, Any], is_heartbeat: bool, heartbeat_failed: bool) -> bool:
  """Policy: always send on alerts/tests; on heartbeat send only per config."""
  if not is_heartbeat:
    return True
  if heartbeat_failed:
    return bool(discord_cfg.get("send_on_failed_heartbeat", True))
  return bool(discord_cfg.get("send_on_heartbeat", False))


def _mime_for_path(path: Path) -> str:
  return "video/mp4" if path.suffix.lower() == ".mp4" else "image/jpeg"


def _select_attachments(discord_cfg: dict[str, Any], captured_files: dict[str, Path]) -> list[Path]:
  existing = [p for p in captured_files.values() if isinstance(p, Path) and p.is_file()]
  if not existing:
    return []
  if discord_cfg.get("attach_all_cameras", True):
    return existing
  return [existing[0]]


def _build_payload(
  discord_cfg: dict[str, Any],
  reason: str,
  delta_text: str,
  is_heartbeat: bool,
  heartbeat_failed: bool,
  failure_detail: str,
  attachments: list[Path],
) -> dict[str, Any]:
  ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
  if reason == "test":
    title = "Sentry Test Notification"
    description = "Zoompilot Sentry Mode Discord webhook test."
    color = 0x3B82F6  # blue
  elif is_heartbeat and heartbeat_failed:
    title = "Sentry FAILED HEARTBEAT"
    detail = failure_detail or "heartbeat check failed"
    description = f"Heartbeat check failed: {detail}"
    color = 0xE13E36  # red
  elif is_heartbeat:
    title = "Sentry Heartbeat"
    description = "Periodic Sentry Mode heartbeat."
    color = 0x48D086  # green
  else:
    title = f"Sentry Alert: {reason.upper()}"
    description = f"Detected **{reason.upper()}** event."
    if delta_text:
      description += f"\nDelta: `{delta_text}`"
    color = 0xF59E0B if reason.lower() == "tilt" else 0xE13E36

  embed: dict[str, Any] = {
    "title": title,
    "description": description,
    "color": color,
    "timestamp": ts_iso,
  }
  if attachments:
    first_img = next((p for p in attachments if p.suffix.lower() in (".jpg", ".jpeg", ".png")), None)
    if first_img is not None:
      embed["image"] = {"url": f"attachment://{first_img.name}"}
    embed["footer"] = {"text": f"{len(attachments)} attachment(s)"}

  return {
    "username": str(discord_cfg.get("username") or "Zoompilot Sentry"),
    "embeds": [embed],
  }


def _post_multipart_urllib(url: str, payload: dict[str, Any], attachments: list[Path], timeout_sec: float) -> int:
  boundary = f"----SentryBoundary{uuid.uuid4().hex}"
  body = bytearray()

  def _add_field(name: str, value: bytes, filename: str | None = None, content_type: str = "application/json") -> None:
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    if filename is not None:
      safe_fn = "".join(ch for ch in filename if ch not in ('"', "\r", "\n", "\\"))
      body.extend(
        f'Content-Disposition: form-data; name="{name}"; filename="{safe_fn}"\r\n'.encode("utf-8")
      )
    else:
      body.extend(f'Content-Disposition: form-data; name="{name}"\r\n'.encode("utf-8"))
    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    body.extend(value)
    body.extend(b"\r\n")

  _add_field("payload_json", json.dumps(payload).encode("utf-8"), content_type="application/json")
  for idx, path in enumerate(attachments):
    _add_field(f"files[{idx}]", path.read_bytes(), filename=path.name, content_type=_mime_for_path(path))
  body.extend(f"--{boundary}--\r\n".encode("ascii"))

  req = urllib.request.Request(
    url,
    data=bytes(body),
    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    method="POST",
  )
  with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
    return int(getattr(resp, "status", 204))


def send_discord_alert(
  discord_cfg: dict[str, Any],
  captured_files: dict[str, Path],
  reason: str,
  delta_text: str = "",
  is_heartbeat: bool = False,
  heartbeat_failed: bool = False,
  failure_detail: str = "",
  mock: bool = False,
) -> dict[str, Any]:
  """Send alert + JPEG attachments to a Discord webhook, or log redacted dry-run."""
  if not should_send_discord(discord_cfg, is_heartbeat=is_heartbeat, heartbeat_failed=heartbeat_failed):
    return {"sent": False, "skipped": True, "dry_run": False, "reason": "policy_skip"}

  webhook_url = str(discord_cfg.get("webhook_url") or "").strip()
  enabled = bool(discord_cfg.get("enabled", False))
  timeout_sec = float(discord_cfg.get("timeout_sec", 15))
  attachments = _select_attachments(discord_cfg, captured_files)
  payload = _build_payload(discord_cfg, reason, delta_text, is_heartbeat, heartbeat_failed, failure_detail, attachments)
  redacted_url = redact_webhook_url(webhook_url)
  valid_url = is_valid_discord_webhook_url(webhook_url)

  if not enabled or not valid_url:
    if enabled and webhook_url and not valid_url:
      log.warning("discord rejected invalid/non-https webhook URL: %s", redacted_url)
      return {"sent": False, "dry_run": False, "retryable": False, "error": "invalid_webhook_url"}
    log.info(
      "discord dry-run (%s): POST %s title=%r attachments=%d",
      "mock" if mock else "disabled_or_unconfigured",
      redacted_url,
      payload["embeds"][0]["title"],
      len(attachments),
    )
    return {"sent": False, "dry_run": True, "reason": "disabled_or_unconfigured"}

  try:
    import requests  # type: ignore[import-not-found]
    files = {
      f"files[{idx}]": (p.name, p.read_bytes(), _mime_for_path(p))
      for idx, p in enumerate(attachments)
    }
    resp = requests.post(
      webhook_url,
      data={"payload_json": json.dumps(payload)},
      files=files if files else None,
      timeout=timeout_sec,
    )
    ok = 200 <= resp.status_code < 300
    if ok:
      log.info("discord sent: POST %s status=%d attachments=%d", redacted_url, resp.status_code, len(attachments))
      return {"sent": True, "dry_run": False, "status_code": resp.status_code}
    retryable = resp.status_code == 429 or resp.status_code >= 500
    log.warning("discord rejected: POST %s status=%d", redacted_url, resp.status_code)
    return {"sent": False, "dry_run": False, "retryable": retryable, "status_code": resp.status_code}
  except ImportError:
    try:
      code = _post_multipart_urllib(webhook_url, payload, attachments, timeout_sec)
      ok = 200 <= code < 300
      log.info("discord sent (urllib): POST %s status=%d attachments=%d", redacted_url, code, len(attachments))
      return {"sent": ok, "dry_run": False, "status_code": code}
    except urllib.error.HTTPError as exc:
      retryable = exc.code == 429 or exc.code >= 500
      log.warning("discord HTTP error: POST %s status=%d", redacted_url, exc.code)
      return {"sent": False, "dry_run": False, "retryable": retryable, "status_code": exc.code}
    except Exception as exc:
      log.warning("discord failed: POST %s error=%s", redacted_url, exc.__class__.__name__)
      return {"sent": False, "dry_run": False, "retryable": True, "error": exc.__class__.__name__}
  except Exception as exc:
    log.warning("discord failed: POST %s error=%s", redacted_url, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": True, "error": exc.__class__.__name__}
