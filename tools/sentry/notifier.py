"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

ntfy HTTP PUT alert uploader with strict token/topic redaction.
"""

from __future__ import annotations

import logging
import urllib.parse
from pathlib import Path
from typing import Any

import requests  # type: ignore[import-not-found]

from tools.sentry.config import redact_secret

log = logging.getLogger("sentry.notifier")

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def is_valid_ntfy_server_url(url: str) -> bool:
  """Require HTTPS for remote ntfy servers (allow HTTP only for loopback dev/testing)."""
  try:
    parsed = urllib.parse.urlparse(str(url or "").strip())
  except ValueError:
    return False
  scheme = parsed.scheme.lower()
  host = (parsed.hostname or "").lower()
  if not host:
    return False
  if scheme == "https":
    return True
  return scheme == "http" and host in _LOOPBACK_HOSTS


def _build_headers(ntfy_cfg: dict[str, Any], image_path: Path, reason: str, delta_text: str, is_heartbeat: bool) -> dict[str, str]:
  if is_heartbeat:
    title = "Sentry Heartbeat"
    priority = str(ntfy_cfg.get("heartbeat_priority", 2))
    tags = ntfy_cfg.get("heartbeat_tags", ["white_check_mark"])
  else:
    suffix = f" ({delta_text})" if delta_text else ""
    title = f"Sentry Alert: {reason.upper()}{suffix}"
    priority = str(ntfy_cfg.get("bump_priority", 4))
    tags = ntfy_cfg.get("bump_tags", ["rotating_light", "car"])

  headers = {
    "Title": title,
    "Filename": image_path.name,
    "Priority": priority,
    "Tags": ",".join(str(t) for t in tags),
  }
  token = str(ntfy_cfg.get("token") or "").strip()
  if token:
    headers["Authorization"] = f"Bearer {token}"
  return headers


def _sanitized_headers(headers: dict[str, str]) -> dict[str, str]:
  clean = dict(headers)
  if "Authorization" in clean:
    clean["Authorization"] = "Bearer <redacted>"
  return clean


def send_ntfy_alert(
  ntfy_cfg: dict[str, Any],
  captured_files: dict[str, Path],
  reason: str,
  delta_text: str = "",
  is_heartbeat: bool = False,
  mock: bool = False,
) -> dict[str, Any]:
  """Upload the selected JPEG via HTTP PUT to ntfy, or log redacted dry-run metadata."""
  if not captured_files:
    log.warning("ntfy skipped: no captured image available for reason=%s", reason)
    return {"sent": False, "dry_run": True, "reason": "no_image"}

  attach_cam = str(ntfy_cfg.get("attach_camera") or "front").lower()
  image_path = captured_files.get(attach_cam) or next(iter(captured_files.values()))

  server_url = str(ntfy_cfg.get("server_url") or "https://ntfy.sh").strip().rstrip("/")
  topic = str(ntfy_cfg.get("topic") or "").strip()
  enabled = bool(ntfy_cfg.get("enabled", False))
  timeout_sec = float(ntfy_cfg.get("timeout_sec", 15))
  effective_timeout = max(timeout_sec, 120.0) if image_path.suffix.lower() == ".mp4" else timeout_sec

  headers = _build_headers(ntfy_cfg, image_path, reason, delta_text, is_heartbeat)
  redacted_url = f"{server_url}/{redact_secret(topic)}"
  safe_headers = _sanitized_headers(headers)

  try:
    size_bytes = image_path.stat().st_size
  except OSError:
    log.warning("ntfy skipped: attachment missing or unreadable for reason=%s", reason)
    return {"sent": False, "dry_run": False, "retryable": False, "error": "file_missing"}

  if not enabled or not topic:
    log.info(
      "ntfy dry-run (%s): PUT %s headers=%s bytes=%d",
      "mock" if mock else "disabled_or_no_topic",
      redacted_url,
      safe_headers,
      size_bytes,
    )
    return {"sent": False, "dry_run": True, "reason": "disabled_or_no_topic", "bytes": size_bytes}

  if not is_valid_ntfy_server_url(server_url):
    log.warning("ntfy rejected insecure/invalid server URL: %s", redacted_url)
    return {"sent": False, "dry_run": False, "error": "invalid_server_url"}

  try:
    payload = image_path.read_bytes()
  except FileNotFoundError:
    log.warning("ntfy skipped: attachment missing before upload for reason=%s", reason)
    return {"sent": False, "dry_run": False, "retryable": False, "error": "file_missing"}
  except OSError as exc:
    log.warning("ntfy failed reading attachment: %s", exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "retryable": False, "error": exc.__class__.__name__}

  url = f"{server_url}/{topic}"
  try:
    resp = requests.put(url, data=payload, headers=headers, timeout=effective_timeout)
    ok = 200 <= resp.status_code < 300
    if ok:
      log.info("ntfy uploaded: PUT %s status=%d bytes=%d", redacted_url, resp.status_code, len(payload))
    else:
      log.warning("ntfy upload rejected: PUT %s status=%d", redacted_url, resp.status_code)
    return {"sent": ok, "dry_run": False, "status_code": resp.status_code}
  except Exception as exc:
    log.warning("ntfy upload failed: PUT %s error=%s", redacted_url, exc.__class__.__name__)
    return {"sent": False, "dry_run": False, "error": exc.__class__.__name__}
