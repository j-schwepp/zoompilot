"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Unit and integration tests for Zoompilot Sentry Mode.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from tools.sentry import capture, config, env, imu, notifier


def test_config_auto_create_and_deep_merge(tmp_path: Path) -> None:
  cfg, cfg_path = config.load_config(tmp_path)
  assert cfg_path == tmp_path / "config.json"
  assert cfg_path.is_file()
  assert cfg["ntfy"]["enabled"] is False
  assert cfg["ntfy"]["server_url"] == "https://ntfy.sh"
  assert cfg["capture"]["output_dir"] == str(tmp_path / "captures")
  assert (tmp_path / "captures").is_dir()

  # Partial override must preserve missing nested keys.
  cfg_path.write_text(json.dumps({"imu": {"accel_delta_mps2": 1.2}, "ntfy": {"enabled": True}}), encoding="utf-8")
  merged, _ = config.load_config(tmp_path)
  assert merged["imu"]["accel_delta_mps2"] == 1.2
  assert merged["imu"]["tilt_delta_deg"] == 2.5
  assert merged["ntfy"]["enabled"] is True
  assert merged["ntfy"]["timeout_sec"] == 15


def test_config_invalid_json_falls_back_to_defaults(tmp_path: Path) -> None:
  (tmp_path / "config.json").write_text("{not valid json", encoding="utf-8")
  merged, _ = config.load_config(tmp_path)
  assert merged["imu"]["startup_grace_sec"] == 30
  assert merged["ntfy"]["enabled"] is False


def test_redact_secret_never_leaks_value() -> None:
  assert config.redact_secret("") == "<empty>"
  assert config.redact_secret("super_secret_token_12345") == "<redacted>"
  assert "super_secret" not in config.redact_secret("super_secret_token_12345", keep_tail=4)
  assert config.redact_secret("super_secret_token_12345", keep_tail=4) == "***2345"


def test_env_mock_paths_flags_and_transition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  flag = tmp_path / "sentry_mode"
  data = tmp_path / "sentry"
  monkeypatch.setenv("SENTRY_MOCK", "1")
  monkeypatch.setenv("SENTRY_FLAG_PATH", str(flag))
  monkeypatch.setenv("SENTRY_DATA_DIR", str(data))

  assert env.is_mock_mode() is True
  assert env.get_flag_path() == flag
  assert env.get_data_dir() == data
  assert env.is_sentry_enabled() is False

  env.enable_sentry_flag()
  assert env.is_sentry_enabled() is True

  env.disable_sentry_flag()
  assert env.is_sentry_enabled() is False

  closed = []
  with patch("subprocess.run") as mock_run:
    with pytest.raises(SystemExit) as exc:
      env.trigger_transition(mock=True, close_ui_fn=lambda: closed.append(True))
    assert exc.value.code == env.TRANSITION_EXIT_CODE
    assert closed == [True]
    mock_run.assert_not_called()


def test_imu_detector_grace_bump_tilt_and_cooldown() -> None:
  det = imu.ImuDetector(
    {
      "accel_delta_mps2": 0.6,
      "tilt_delta_deg": 2.5,
      "tilt_sustain_sec": 3.0,
      "ema_alpha": 0.05,
      "startup_grace_sec": 10.0,
    },
    cooldown_sec=30.0,
    start_time=0.0,
  )

  # Initialize baseline and spike during startup grace -> suppressed.
  assert det.process_sample(0.0, 0.0, 9.81, now=0.0) is None
  assert det.process_sample(0.0, 0.0, 12.0, now=5.0) is None

  # After grace, steady sample returns None.
  assert det.process_sample(0.0, 0.0, 9.81, now=11.0) is None

  # Vertical bump event triggers immediately.
  bump = det.process_sample(0.0, 0.0, 10.9, now=12.0)
  assert bump is not None and bump.reason == "bump"

  # Within cooldown -> suppressed.
  assert det.process_sample(0.0, 0.0, 12.0, now=20.0) is None

  # Transient horizontal bump returning before tilt_sustain_sec fires "bump" (not "tilt").
  assert det.process_sample(0.0, 1.0, 9.81, now=45.0) is None
  horiz_bump = det.process_sample(0.0, 0.0, 9.81, now=45.5)
  assert horiz_bump is not None and horiz_bump.reason == "bump"

  # Sustained static tilt waits for tilt_sustain_sec before firing "tilt".
  assert det.process_sample(0.0, 1.5, 9.7, now=80.0) is None
  assert det.process_sample(0.0, 1.5, 9.7, now=81.5) is None
  tilt = det.process_sample(0.0, 1.5, 9.7, now=83.1)
  assert tilt is not None and tilt.reason == "tilt"

  # Cooldown bump must not leak into a phantom post-cooldown "bump" on settle.
  assert det.process_sample(0.0, 1.0, 9.81, now=112.0) is None  # during cooldown (ends at 113.1)
  assert det.process_sample(0.0, 0.0, 9.81, now=113.5) is None  # settled right after cooldown

  # Tilt starting during cooldown must sustain for the full tilt_sustain_sec after cooldown expires.
  bump2 = det.process_sample(0.0, 0.0, 10.9, now=120.0)  # cooldown until 150.0
  assert bump2 is not None and bump2.reason == "bump"
  assert det.process_sample(0.0, 1.5, 9.7, now=145.0) is None  # mid-cooldown tilt ignored
  assert det.process_sample(0.0, 1.5, 9.7, now=150.5) is None  # must NOT fire immediately
  assert det.process_sample(0.0, 1.5, 9.7, now=153.4) is None
  tilt2 = det.process_sample(0.0, 1.5, 9.7, now=153.6)
  assert tilt2 is not None and tilt2.reason == "tilt"


def test_mock_capture_and_pruning(tmp_path: Path) -> None:
  cap_cfg = {
    "output_dir": str(tmp_path / "captures"),
    "cameras": ["front", "driver"],
    "jpeg_quality": 80,
    "max_storage_mb": 10,
  }
  saved = capture.capture_frames(cap_cfg, mock=True, reason="bump", delta_text="accel=1.10 m/s^2", allow_live=False)
  assert set(saved.keys()) == {"front", "driver"}
  for path in saved.values():
    assert path.is_file()
    with Image.open(path) as img:
      assert img.format == "JPEG"
      assert img.size == (640, 360)

  # Make an older file and verify pruning removes oldest first while keeping newest.
  out_dir = Path(cap_cfg["output_dir"])
  old_file = out_dir / "19990101_000000_bump_front.jpg"
  old_file.write_bytes(b"\xff\xd8" + b"0" * 4096)
  os.utime(old_file, (1000, 1000))
  removed = capture.prune_captures(out_dir, max_storage_mb=0.001)
  assert removed >= 1
  assert not old_file.exists()
  assert capture.count_capture_events(out_dir) >= 1


def test_notifier_dry_run_redacts_secrets(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
  img_path = tmp_path / "test_front.jpg"
  img_path.write_bytes(b"fake-jpeg-bytes")

  secret_topic = "my_very_private_topic_xyz987"
  secret_token = "tk_super_secret_bearer_token"
  ntfy_cfg = {
    "enabled": False,
    "server_url": "https://ntfy.sh",
    "topic": secret_topic,
    "token": secret_token,
    "attach_camera": "front",
    "bump_priority": 4,
    "bump_tags": ["rotating_light", "car"],
  }
  with caplog.at_level(logging.INFO, logger="sentry.notifier"):
    res = notifier.send_ntfy_alert(ntfy_cfg, {"front": img_path}, reason="bump", delta_text="1.0", mock=True)

  assert res["dry_run"] is True
  assert res["sent"] is False
  assert secret_topic not in caplog.text
  assert secret_token not in caplog.text
  assert "<redacted>" in caplog.text


def test_notifier_put_upload_headers_and_payload(tmp_path: Path) -> None:
  img_path = tmp_path / "alert_front.jpg"
  img_bytes = b"\xff\xd8\xff\xe0MOCKJPEG"
  img_path.write_bytes(img_bytes)

  ntfy_cfg = {
    "enabled": True,
    "server_url": "https://ntfy.example.org/",
    "topic": "secret_topic_abc",
    "token": "secret_token_xyz",
    "attach_camera": "front",
    "bump_priority": 4,
    "heartbeat_priority": 2,
    "bump_tags": ["rotating_light", "car"],
    "heartbeat_tags": ["white_check_mark"],
    "timeout_sec": 7,
  }
  mock_resp = MagicMock(status_code=200)
  with patch("requests.put", return_value=mock_resp) as mock_put:
    res = notifier.send_ntfy_alert(ntfy_cfg, {"front": img_path}, reason="tilt", delta_text="4.2 deg", is_heartbeat=False, mock=False)

  assert res["sent"] is True
  assert res["status_code"] == 200
  mock_put.assert_called_once()
  args, kwargs = mock_put.call_args
  assert args[0] == "https://ntfy.example.org/secret_topic_abc"
  assert kwargs["data"] == img_bytes
  assert kwargs["timeout"] == 7.0
  headers = kwargs["headers"]
  assert headers["Filename"] == "alert_front.jpg"
  assert headers["Priority"] == "4"
  assert headers["Tags"] == "rotating_light,car"
  assert headers["Authorization"] == "Bearer secret_token_xyz"
  assert "TILT" in headers["Title"]


def test_install_device_idempotent_and_backup(tmp_path: Path) -> None:
  script = Path(__file__).resolve().parent / "install_device.sh"
  cont = tmp_path / "continue.sh"
  data_dir = tmp_path / "data_sentry"
  original = "#!/usr/bin/env bash\n\ncd /data/openpilot\nexec ./launch_openpilot.sh\n"
  cont.write_text(original, encoding="utf-8")

  cmd = ["bash", str(script), "--continue-path", str(cont), "--data-dir", str(data_dir), "--repo-dir", "/data/openpilot"]
  r1 = subprocess.run(cmd, capture_output=True, text=True, check=False)
  assert r1.returncode == 0, r1.stderr
  bak = tmp_path / "continue.sh.bak"
  assert bak.read_text(encoding="utf-8") == original
  assert (data_dir / "config.json").is_file()

  patched_once = cont.read_text(encoding="utf-8")
  assert patched_once.count("# >>> SENTRY MODE BOOT GATE") == 1
  assert "exec ./launch_openpilot.sh" in patched_once

  # Run a second time -> must stay idempotent and keep original backup.
  r2 = subprocess.run(cmd, capture_output=True, text=True, check=False)
  assert r2.returncode == 0, r2.stderr
  assert cont.read_text(encoding="utf-8").count("# >>> SENTRY MODE BOOT GATE") == 1
  assert bak.read_text(encoding="utf-8") == original

  # Syntax check generated continue.sh.
  r3 = subprocess.run(["bash", "-n", str(cont)], capture_output=True, text=True, check=False)
  assert r3.returncode == 0, r3.stderr


def test_list_captures_and_parse_meta(tmp_path: Path) -> None:
  older = tmp_path / "20261223_100000_heartbeat_front.jpg"
  newer = tmp_path / "20261223_160812_bump_driver.jpg"
  older.write_bytes(b"old")
  newer.write_bytes(b"new")

  events = capture.list_capture_events(tmp_path)
  assert [ev.event_id for ev in events] == ["20261223_160812_bump", "20261223_100000_heartbeat"]
  assert capture.parse_capture_parts(newer) == ("CABIN CAM | BUMP", "2026-12-23 16:08:12")
  assert capture.parse_capture_parts(tmp_path / "custom_snap.jpg") == ("custom_snap", "")


def test_mock_capture_png_roundtrip_for_raylib(tmp_path: Path) -> None:
  import raylib_nb as rl_mod
  from tools.sentry import sentry_ui

  img = capture._render_mock_frame("front", "bump", "2026-12-23 16:08:12", "accel=1.10 m/s^2")
  jpg = tmp_path / "20261223_160812_bump_front.jpg"
  img.save(jpg, format="JPEG", quality=80)

  fake_img = MagicMock()
  fake_tex = MagicMock(width=320, height=180)
  with patch("tempfile.mkstemp", side_effect=AssertionError("must not write temp PNGs")), \
       patch.object(rl_mod, "gen_image_color", return_value=fake_img) as mock_gen, \
       patch.object(rl_mod, "load_texture_from_image", return_value=fake_tex), \
       patch.object(rl_mod, "unload_image"), \
       patch.object(rl_mod, "set_texture_filter"), \
       patch.object(rl_mod, "update_texture") as mock_upd:
    tex = sentry_ui._load_capture_texture(jpg, 536, 198)
  assert tex is fake_tex
  mock_gen.assert_called_once()
  mock_upd.assert_called_once()


def test_mock_capture_prefers_live_visionipc_frame(tmp_path: Path) -> None:
  import numpy as np

  fake_rgb = np.full((120, 160, 3), [30, 140, 220], dtype=np.uint8)
  cap_cfg = {
    "output_dir": str(tmp_path / "captures"),
    "cameras": ["front", "driver"],
    "jpeg_quality": 85,
    "max_storage_mb": 10,
  }
  with patch("tools.sentry.capture._capture_live_visionipc_frames", return_value={"driver": fake_rgb}):
    saved = capture.capture_frames(cap_cfg, mock=True, reason="bump", delta_text="1.0")

  assert list(saved.keys()) == ["driver"]
  assert saved["driver"].is_file()
  with Image.open(saved["driver"]) as img:
    assert img.size == (160, 120)
    r, g, b = img.getpixel((80, 60))
    assert abs(r - 30) < 15 and abs(g - 140) < 15 and abs(b - 220) < 15


def test_email_config_save_preserves_credentials_and_redacts(tmp_path: Path) -> None:
  cfg, cfg_path = config.load_config(tmp_path)
  assert cfg["email"]["enabled"] is False
  assert cfg["email"]["provider"] == "smtp"
  assert cfg["email"]["send_on_failed_heartbeat"] is True
  assert cfg["email"]["send_on_heartbeat"] is False

  # Write SMTP credentials first.
  cfg["email"]["username"] = "sender@example.com"
  cfg["email"]["password"] = "app_secret_pw"
  cfg["email"]["smtp_host"] = "smtp.gmail.com"
  config.write_config_atomic(cfg_path, cfg)

  # Saving recipient via Gmail helper must preserve existing credentials.
  updated = config.save_gmail_settings(cfg_path, gmail_addr="alice@example.com, bob@example.org", enabled=True)
  assert updated["email"]["enabled"] is True
  assert updated["email"]["to_addrs"] == ["alice@example.com", "bob@example.org"]
  assert updated["email"]["username"] == "sender@example.com"
  assert updated["email"]["password"] == "app_secret_pw"

  red = config.redact_email("alice@example.com")
  assert "alice" not in red
  assert red == "<redacted>@example.com"


def test_email_policy_and_dry_run_redaction(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
  from tools.sentry import email_notifier

  email_cfg = {
    "enabled": False,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "private_user@example.com",
    "password": "super_secret_password",
    "from_addr": "private_sender@example.com",
    "to_addrs": ["private_dest@example.org"],
    "attach_all_cameras": True,
    "send_on_heartbeat": False,
    "send_on_failed_heartbeat": True,
  }
  assert email_notifier.should_send_email(email_cfg, is_heartbeat=False, heartbeat_failed=False) is True
  assert email_notifier.should_send_email(email_cfg, is_heartbeat=True, heartbeat_failed=False) is False
  assert email_notifier.should_send_email(email_cfg, is_heartbeat=True, heartbeat_failed=True) is True

  img = tmp_path / "bump_front.jpg"
  img.write_bytes(b"\xff\xd8\xff\xe0TEST")

  # Healthy heartbeat is skipped silently.
  skip = email_notifier.send_email_alert(email_cfg, {"front": img}, reason="heartbeat", is_heartbeat=True, heartbeat_failed=False)
  assert skip["skipped"] is True

  # Failed heartbeat logs redacted dry-run without exposing PII/secrets.
  with caplog.at_level(logging.INFO, logger="sentry.email"):
    res = email_notifier.send_email_alert(
      email_cfg, {"front": img}, reason="heartbeat", is_heartbeat=True, heartbeat_failed=True, failure_detail="overdue"
    )
  assert res["dry_run"] is True
  assert "private_user" not in caplog.text
  assert "super_secret_password" not in caplog.text
  assert "private_sender" not in caplog.text
  assert "private_dest" not in caplog.text
  assert "<redacted>@example.org" in caplog.text


def test_email_smtp_attaches_all_cameras_with_starttls(tmp_path: Path) -> None:
  from tools.sentry import email_notifier

  f1 = tmp_path / "20261223_120000_bump_front.jpg"
  f2 = tmp_path / "20261223_120000_bump_driver.jpg"
  f1.write_bytes(b"\xff\xd8FRONT")
  f2.write_bytes(b"\xff\xd8DRIVER")

  email_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "sender@example.com",
    "password": "app_password",
    "from_addr": "sender@example.com",
    "to_addrs": ["dest@example.com"],
    "attach_all_cameras": True,
    "timeout_sec": 10,
  }
  fake_smtp = MagicMock()
  fake_smtp.__enter__.return_value = fake_smtp
  with patch("smtplib.SMTP", return_value=fake_smtp) as mock_cls:
    res = email_notifier.send_email_alert(email_cfg, {"front": f1, "driver": f2}, reason="bump", delta_text="1.1 m/s^2")

  import ssl
  assert res["sent"] is True
  mock_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=10.0)
  fake_smtp.starttls.assert_called_once()
  tls_ctx = fake_smtp.starttls.call_args.kwargs.get("context")
  assert isinstance(tls_ctx, ssl.SSLContext)
  assert tls_ctx.verify_mode == ssl.CERT_REQUIRED
  assert tls_ctx.check_hostname is True
  fake_smtp.login.assert_called_once_with("sender@example.com", "app_password")
  import email as _email_mod
  import email.policy as _email_policy
  sent_raw = fake_smtp.sendmail.call_args.args[2]
  sent_msg = _email_mod.message_from_bytes(sent_raw, policy=_email_policy.default)
  assert "BUMP Alert" in sent_msg["Subject"]
  html_part = sent_msg.get_body(preferencelist=("html",))
  assert html_part is not None
  html_text = html_part.get_content()
  assert "cid:sentry-img-0@zoompilot.local" in html_text
  assert "cid:sentry-img-1@zoompilot.local" in html_text
  inline_parts = [
    p for p in sent_msg.walk()
    if p.get_content_maintype() == "image" and p.get_content_disposition() == "inline"
  ]
  assert [p.get_filename() for p in inline_parts] == [f1.name, f2.name]
  assert [p["Content-ID"].strip("<>") for p in inline_parts] == [
    "sentry-img-0@zoompilot.local",
    "sentry-img-1@zoompilot.local",
  ]
  assert list(sent_msg.iter_attachments()) == []


def test_email_resend_posts_base64_attachments(tmp_path: Path) -> None:
  import base64
  from tools.sentry import email_notifier

  f1 = tmp_path / "bump_front.jpg"
  f1.write_bytes(b"\xff\xd8RESEND")
  email_cfg = {
    "enabled": True,
    "provider": "resend",
    "api_key": "re_test_key",
    "from_addr": "sentry@example.com",
    "to_addrs": ["dest@example.com"],
    "attach_all_cameras": True,
    "timeout_sec": 9,
  }
  mock_resp = MagicMock(status_code=200)
  with patch("requests.post", return_value=mock_resp) as mock_post:
    res = email_notifier.send_email_alert(email_cfg, {"front": f1}, reason="tilt", delta_text="3.5 deg")

  assert res["sent"] is True
  args, kwargs = mock_post.call_args
  assert args[0] == email_notifier.RESEND_API_URL
  assert kwargs["headers"]["Authorization"] == "Bearer re_test_key"
  assert "cid:sentry-img-0@zoompilot.local" in kwargs["json"]["html"]
  att = kwargs["json"]["attachments"][0]
  assert att["content_id"] == "sentry-img-0@zoompilot.local"
  assert att["content"] == base64.b64encode(b"\xff\xd8RESEND").decode("ascii")


def test_email_embeds_photo_and_attaches_mp4_together(tmp_path: Path) -> None:
  import base64
  from tools.sentry import email_notifier

  f_front = tmp_path / "20261226_120000_bump_front.jpg"
  f_driver = tmp_path / "20261226_120000_bump_driver.jpg"
  mp4 = tmp_path / "20261226_120000_bump_front.mp4"
  f_front.write_bytes(b"\xff\xd8FRONT")
  f_driver.write_bytes(b"\xff\xd8DRIVER")
  mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42CLIP")

  # Even with attach_all_cameras=False, matching photo is embedded inline AND MP4 is attached.
  smtp_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "sender@example.com",
    "password": "pw",
    "from_addr": "sender@example.com",
    "to_addrs": ["dest@example.com"],
    "attach_all_cameras": False,
  }
  fake_smtp = MagicMock()
  fake_smtp.__enter__.return_value = fake_smtp
  with patch("smtplib.SMTP", return_value=fake_smtp) as mock_smtp_cls:
    res_s = email_notifier.send_email_alert(
      smtp_cfg,
      {"driver": f_driver, "front": f_front, "front_video": mp4},
      reason="bump",
      delta_text="1.0 m/s^2",
    )
  assert res_s["sent"] is True
  assert mock_smtp_cls.call_args.kwargs.get("timeout") == 240.0
  import email as _email_mod
  import email.policy as _email_policy
  sent_msg = _email_mod.message_from_bytes(fake_smtp.sendmail.call_args.args[2], policy=_email_policy.default)
  html_text = sent_msg.get_body(preferencelist=("html",)).get_content()
  assert "cid:sentry-img-0@zoompilot.local" in html_text
  assert mp4.name in html_text
  inline_imgs = [
    p for p in sent_msg.walk()
    if p.get_content_maintype() == "image" and p.get_content_disposition() == "inline"
  ]
  assert [p.get_filename() for p in inline_imgs] == [f_front.name]
  vids = list(sent_msg.iter_attachments())
  assert len(vids) == 1 and vids[0].get_content_type() == "video/mp4" and vids[0].get_filename() == mp4.name

  # Resend embeds inline photo with content_id AND attaches MP4 without content_id.
  resend_cfg = {
    "enabled": True,
    "provider": "resend",
    "api_key": "re_test_key",
    "from_addr": "sentry@example.com",
    "to_addrs": ["dest@example.com"],
    "attach_all_cameras": False,
  }
  with patch("requests.post", return_value=MagicMock(status_code=200)) as mock_post:
    res_r = email_notifier.send_email_alert(
      resend_cfg,
      {"driver": f_driver, "front": f_front, "front_video": mp4},
      reason="bump",
      delta_text="1.0 m/s^2",
    )
  assert res_r["sent"] is True
  payload = mock_post.call_args.kwargs["json"]
  assert "cid:sentry-img-0@zoompilot.local" in payload["html"]
  assert len(payload["attachments"]) == 2
  img_att, vid_att = payload["attachments"]
  assert img_att["filename"] == f_front.name and img_att["content_id"] == "sentry-img-0@zoompilot.local"
  assert vid_att["filename"] == mp4.name and "content_id" not in vid_att
  assert vid_att["content"] == base64.b64encode(b"\x00\x00\x00\x18ftypmp42CLIP").decode("ascii")


def test_controller_sends_single_combined_email_with_photo_and_video(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["email"]["enabled"] = True
  cfg["email"]["to_addrs"] = ["dest@example.com"]
  cfg["email"]["username"] = "sender@example.com"
  cfg["email"]["password"] = "pw"
  cfg["video"]["enabled"] = True

  jpg_front = tmp_path / "20261226_120000_bump_front.jpg"
  jpg_driver = tmp_path / "20261226_120000_bump_driver.jpg"
  mp4_front = tmp_path / "20261226_120000_bump_front.mp4"
  mp4_driver = tmp_path / "20261226_120000_bump_driver.mp4"
  jpg_front.write_bytes(b"\xff\xd8FRONT")
  jpg_driver.write_bytes(b"\xff\xd8DRIVER")
  mp4_front.write_bytes(b"\x00\x00\x00\x18ftypmp42FRONT")
  mp4_driver.write_bytes(b"\x00\x00\x00\x18ftypmp42DRIVER")

  # Case 1: dual-camera video clips succeed -> send_email_alert called ONCE with both photos and both clips.
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  with patch("tools.sentry.sentry_main.capture_frames", return_value={"front": jpg_front, "driver": jpg_driver}), \
       patch("tools.sentry.sentry_main.record_event_clips", return_value={"front": mp4_front, "driver": mp4_driver}), \
       patch("tools.sentry.sentry_main.send_email_alert", return_value={"sent": True, "dry_run": False}) as mock_email, \
       patch("tools.sentry.sentry_main.send_ntfy_alert", return_value={"sent": False, "dry_run": True}), \
       patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": False, "dry_run": True}):
    ctrl._execute_capture("bump", "1.2 m/s^2", is_heartbeat=False)
    with ctrl._video_thread_lock:
      vt1 = ctrl._video_thread
    assert vt1 is not None
    vt1.join(timeout=3.0)
    assert not vt1.is_alive()

  assert mock_email.call_count == 1
  files_arg = mock_email.call_args.args[1]
  assert files_arg["front"] == jpg_front
  assert files_arg["driver"] == jpg_driver
  assert files_arg["front_video"] == mp4_front
  assert files_arg["driver_video"] == mp4_driver

  # Case 2: video recording fails ({}) -> still sends photo email ONCE so alert is never dropped.
  with patch("tools.sentry.sentry_main.capture_frames", return_value={"front": jpg_front, "driver": jpg_driver}), \
       patch("tools.sentry.sentry_main.record_event_clips", return_value={}), \
       patch("tools.sentry.sentry_main.send_email_alert", return_value={"sent": True, "dry_run": False}) as mock_email2, \
       patch("tools.sentry.sentry_main.send_ntfy_alert", return_value={"sent": False, "dry_run": True}), \
       patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": False, "dry_run": True}):
    ctrl._execute_capture("bump", "1.2 m/s^2", is_heartbeat=False)
    with ctrl._video_thread_lock:
      vt2 = ctrl._video_thread
    assert vt2 is not None
    vt2.join(timeout=3.0)
    assert not vt2.is_alive()

  assert mock_email2.call_count == 1
  files_arg2 = mock_email2.call_args.args[1]
  assert files_arg2 == {"front": jpg_front, "driver": jpg_driver}


def test_controller_failed_heartbeat_triggers_email_and_retries(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["email"]["enabled"] = True
  cfg["email"]["to_addrs"] = ["dest@example.com"]
  cfg["email"]["username"] = "sender@example.com"
  cfg["email"]["password"] = "pw"

  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  with patch("tools.sentry.sentry_main.capture_frames", return_value={}), \
       patch("tools.sentry.sentry_main.send_email_alert", return_value={"sent": False, "dry_run": False, "retryable": True}) as mock_email:
    ctrl._execute_capture("heartbeat", "periodic", is_heartbeat=True)

  mock_email.assert_called_once()
  assert mock_email.call_args.kwargs["heartbeat_failed"] is True
  assert len(ctrl._pending_emails) == 1

  with patch("tools.sentry.sentry_main.send_email_alert", return_value={"sent": True, "dry_run": False}):
    ctrl._retry_pending_alerts()
  assert len(ctrl._pending_emails) == 0


def test_discord_config_and_webhook_redaction(tmp_path: Path) -> None:
  cfg, cfg_path = config.load_config(tmp_path)
  assert cfg["discord"]["enabled"] is False
  assert cfg["discord"]["send_on_failed_heartbeat"] is True
  assert cfg["discord"]["send_on_heartbeat"] is False

  secret_url = "https://discord.com/api/webhooks/123456789012345/abcDEF_secretTokenXYZ?wait=true"
  redacted = config.redact_webhook_url(secret_url)
  assert "123456789012345" not in redacted
  assert "abcDEF_secretTokenXYZ" not in redacted
  assert "/webhooks/<redacted>" in redacted


def test_discord_policy_dry_run_and_multipart_post(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
  from tools.sentry import discord_notifier

  secret_url = "https://discord.com/api/webhooks/987654321/superSecretToken"
  f1 = tmp_path / "20261223_160000_bump_front.jpg"
  f2 = tmp_path / "20261223_160000_bump_driver.jpg"
  f1.write_bytes(b"\xff\xd8FRONT")
  f2.write_bytes(b"\xff\xd8DRIVER")

  d_cfg = {
    "enabled": False,
    "webhook_url": secret_url,
    "username": "Zoompilot Sentry",
    "attach_all_cameras": True,
    "send_on_heartbeat": False,
    "send_on_failed_heartbeat": True,
    "timeout_sec": 8,
  }
  assert discord_notifier.should_send_discord(d_cfg, is_heartbeat=False, heartbeat_failed=False) is True
  assert discord_notifier.should_send_discord(d_cfg, is_heartbeat=True, heartbeat_failed=False) is False
  assert discord_notifier.should_send_discord(d_cfg, is_heartbeat=True, heartbeat_failed=True) is True

  skip = discord_notifier.send_discord_alert(d_cfg, {"front": f1}, reason="heartbeat", is_heartbeat=True, heartbeat_failed=False)
  assert skip["skipped"] is True

  with caplog.at_level(logging.INFO, logger="sentry.discord"):
    dry = discord_notifier.send_discord_alert(d_cfg, {"front": f1}, reason="bump", delta_text="1.2")
  assert dry["dry_run"] is True
  assert "987654321" not in caplog.text
  assert "superSecretToken" not in caplog.text

  d_cfg["enabled"] = True
  mock_resp = MagicMock(status_code=200)
  with patch("requests.post", return_value=mock_resp) as mock_post:
    res = discord_notifier.send_discord_alert(d_cfg, {"front": f1, "driver": f2}, reason="bump", delta_text="1.2")
  assert res["sent"] is True
  args, kwargs = mock_post.call_args
  assert args[0] == secret_url
  assert kwargs["timeout"] == 8.0
  payload = json.loads(kwargs["data"]["payload_json"])
  assert "BUMP" in payload["embeds"][0]["title"]
  assert payload["embeds"][0]["image"]["url"] == f"attachment://{f1.name}"
  assert set(kwargs["files"].keys()) == {"files[0]", "files[1]"}


def test_ntfy_topic_generation_persistence_and_rotation(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["email"]["password"] = "keep_me"
  config.write_config_atomic(cfg_path, cfg)

  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  server, topic1, enabled1 = ctrl.ensure_ntfy_topic()
  assert server == "https://ntfy.sh"
  assert topic1.startswith("zp-sentry-") and len(topic1) == len("zp-sentry-") + 24
  assert enabled1 is True

  # Calling ensure again keeps the same topic.
  _, topic_same, _ = ctrl.ensure_ntfy_topic()
  assert topic_same == topic1

  # Rotation creates a brand-new topic and preserves other config sections.
  _, topic2, enabled2 = ctrl.rotate_ntfy_topic()
  assert topic2 != topic1 and topic2.startswith("zp-sentry-")
  assert enabled2 is True

  reloaded, _ = config.load_config(tmp_path)
  assert reloaded["ntfy"]["topic"] == topic2
  assert reloaded["email"]["password"] == "keep_me"


def test_controller_failed_heartbeat_sends_discord_and_retries(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["discord"]["enabled"] = True
  cfg["discord"]["webhook_url"] = "https://discord.com/api/webhooks/111/tok"

  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  with patch("tools.sentry.sentry_main.capture_frames", return_value={}), \
       patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": False, "dry_run": False, "retryable": True}) as mock_disc:
    ctrl._execute_capture("heartbeat", "periodic", is_heartbeat=True)

  mock_disc.assert_called_once()
  assert mock_disc.call_args.kwargs["heartbeat_failed"] is True
  assert len(ctrl._pending_discord) == 1

  with patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": True, "dry_run": False}):
    ctrl._retry_pending_alerts()
  assert len(ctrl._pending_discord) == 0


def _make_cookie_opener():
  import urllib.request
  return urllib.request.build_opener(urllib.request.HTTPCookieProcessor())


def test_web_setup_auth_save_write_only_secrets_and_test(tmp_path: Path) -> None:
  import urllib.error
  import urllib.parse
  import urllib.request
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  state = {"cfg": cfg, "tested": []}

  def _on_update(new_cfg: dict) -> None:
    state["cfg"] = new_cfg

  def _on_test(channel: str) -> dict:
    state["tested"].append(channel)
    return {"sent": True, "dry_run": False}

  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=_on_update,
    on_test_channel=_on_test,
    mock=True,
    port=0,
  )
  full_url, display_url = srv.start()
  opener = _make_cookie_opener()
  try:
    assert "localhost" not in display_url
    assert "localhost" not in full_url
    # Missing or invalid token -> 403.
    for bad_url in (display_url, f"{display_url}/?k=wrongtoken"):
      try:
        urllib.request.urlopen(bad_url, timeout=5)
        raise AssertionError(f"Expected 403 for {bad_url}")
      except urllib.error.HTTPError as exc:
        assert exc.code == 403

    # Valid token -> 303 cookie exchange to / (no ?k= leaked) -> 200.
    with opener.open(full_url, timeout=5) as resp:
      assert resp.status == 200
      assert "k=" not in resp.geturl()
      page = resp.read().decode("utf-8")
      assert "Sentry Mode Setup" in page

    # Save email with secret password -> persisted, write-only (not echoed in HTML).
    email_form = urllib.parse.urlencode({
      "token": srv.token,
      "provider": "smtp",
      "enabled": "1",
      "to_addrs": "user@example.com",
      "from_addr": "sender@example.com",
      "smtp_host": "smtp.gmail.com",
      "smtp_port": "587",
      "use_tls": "1",
      "username": "sender@example.com",
      "password": "my_ultra_secret_app_password",
    }).encode("utf-8")
    req = urllib.request.Request(f"{display_url}/save/email", data=email_form, method="POST")
    with opener.open(req, timeout=5) as resp:
      html_after = resp.read().decode("utf-8")
      assert "my_ultra_secret_app_password" not in html_after
      assert "Saved (leave blank to keep)" in html_after

    reloaded, _ = config.load_config(tmp_path)
    assert reloaded["email"]["enabled"] is True
    assert reloaded["email"]["password"] == "my_ultra_secret_app_password"
    assert reloaded["email"]["to_addrs"] == ["user@example.com"]

    # Save discord webhook -> write-only (not echoed in HTML).
    secret_hook = "https://discord.com/api/webhooks/123456/secretHookTok"
    disc_form = urllib.parse.urlencode({
      "token": srv.token,
      "enabled": "1",
      "username": "Car Sentry",
      "webhook_url": secret_hook,
    }).encode("utf-8")
    req_d = urllib.request.Request(f"{display_url}/save/discord", data=disc_form, method="POST")
    with opener.open(req_d, timeout=5) as resp:
      html_d = resp.read().decode("utf-8")
      assert "secretHookTok" not in html_d

    # Trigger test email endpoint.
    test_form = urllib.parse.urlencode({
      "token": srv.token,
      "provider": "smtp",
      "enabled": "1",
      "to_addrs": "user@example.com",
      "from_addr": "sender@example.com",
      "smtp_host": "smtp.gmail.com",
      "smtp_port": "587",
      "use_tls": "1",
      "username": "sender@example.com",
      "password": "",
    }).encode("utf-8")
    req_t = urllib.request.Request(f"{display_url}/test/email", data=test_form, method="POST")
    with opener.open(req_t, timeout=5) as resp:
      html_t = resp.read().decode("utf-8")
      assert "Test email alert sent!" in html_t
    assert state["tested"] == ["email"]
  finally:
    srv.stop()
  assert not srv.is_running


def test_backlight_bl_power_and_sudo_sysfs_fallback(tmp_path: Path) -> None:
  from tools.sentry import power

  bl_dir = tmp_path / "panel0-backlight"
  bl_dir.mkdir()
  bright = bl_dir / "brightness"
  bl_pow = bl_dir / "bl_power"
  bright.write_text("180\n", encoding="utf-8")
  bl_pow.write_text("0\n", encoding="utf-8")

  ctl = power.BacklightController(mock=False, backlight_root=tmp_path)
  ctl.sleep()
  assert ctl.is_asleep is True
  assert bright.read_text(encoding="utf-8").strip() == "0"
  assert bl_pow.read_text(encoding="utf-8").strip() == "4"

  ctl.wake()
  assert ctl.is_asleep is False
  assert bl_pow.read_text(encoding="utf-8").strip() == "0"
  assert bright.read_text(encoding="utf-8").strip() == "180"

  # Mock mode never touches sysfs or subprocess.
  with patch("subprocess.run") as mock_run:
    mock_ctl = power.BacklightController(mock=True, backlight_root=tmp_path)
    mock_ctl.sleep()
    mock_ctl.wake()
    res = power.apply_power_saving({"disable_wifi": True, "offline_big_cores": True}, mock=True)
    assert res["wifi"] == "skipped (mock)"
    mock_run.assert_not_called()

  # PermissionError falls back to `sudo tee`.
  target = tmp_path / "ro_node"
  with patch.object(Path, "write_text", side_effect=PermissionError("denied")), \
       patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
    assert power._write_sysfs(target, "0", use_sudo=True) is True
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == ["sudo", "-n", "tee", str(target)]
    assert mock_run.call_args.kwargs["input"] == "0\n"


def test_mici_slider_dialog_slide_left_to_confirm_and_springback() -> None:
  from tools.sentry.sentry_ui import MiciSliderDialogState

  dlg = MiciSliderDialogState()
  now = 10.0
  dt = 1.0 / 60.0
  dlg.open(now)
  assert dlg.active is True
  assert dlg.y_pos == dlg.SCREEN_H

  # Entry slide-up settles at y_pos = 0.
  for _ in range(60):
    now += dt
    assert dlg.update(0.0, 0.0, pressed=False, pointer_down=False, dt=dt, now=now) is None
  assert dlg.y_pos == 0.0

  # Grab right-side circle, drag halfway left (> -268), release -> does NOT confirm and springs back to 0.
  start_x, start_y = 440.0, 120.0
  now += dt
  assert dlg.update(start_x, start_y, pressed=True, pointer_down=True, dt=dt, now=now) is None
  assert dlg.dragging_circle is True
  now += dt
  assert dlg.update(start_x - 180.0, start_y, pressed=False, pointer_down=True, dt=dt, now=now) is None
  assert dlg.scroll_x_filtered == pytest.approx(-180.0)
  now += dt
  assert dlg.update(start_x - 180.0, start_y, pressed=False, pointer_down=False, dt=dt, now=now) is None
  assert dlg.confirmed is False
  for _ in range(60):
    now += dt
    assert dlg.update(start_x - 180.0, start_y, pressed=False, pointer_down=False, dt=dt, now=now) is None
  assert dlg.scroll_x_filtered == 0.0

  # Grab right-side circle, drag past DRAG_THRESHOLD (-268), release -> confirms after CONFIRM_DELAY.
  now += dt
  assert dlg.update(start_x, start_y, pressed=True, pointer_down=True, dt=dt, now=now) is None
  now += dt
  assert dlg.update(start_x - 300.0, start_y, pressed=False, pointer_down=True, dt=dt, now=now) is None
  assert dlg.scroll_x_filtered < dlg.DRAG_THRESHOLD
  now += dt
  assert dlg.update(start_x - 300.0, start_y, pressed=False, pointer_down=False, dt=dt, now=now) is None
  assert dlg.confirmed is True

  outcome = None
  for _ in range(60):
    now += dt
    outcome = dlg.update(start_x - 300.0, start_y, pressed=False, pointer_down=False, dt=dt, now=now)
    if outcome is not None:
      break
  assert outcome == "confirmed"


def test_mici_slider_dialog_swipe_down_to_exit_and_horizontal_lockout() -> None:
  from tools.sentry.sentry_ui import MiciSliderDialogState

  dlg = MiciSliderDialogState()
  now = 20.0
  dt = 1.0 / 60.0
  dlg.open(now)
  for _ in range(60):
    now += dt
    dlg.update(0.0, 0.0, pressed=False, pointer_down=False, dt=dt, now=now)

  # Horizontal left drag from the circle locks out swipe-down even with slight downward drift.
  now += dt
  dlg.update(440.0, 100.0, pressed=True, pointer_down=True, dt=dt, now=now)
  now += dt
  dlg.update(360.0, 125.0, pressed=False, pointer_down=True, dt=dt, now=now)
  assert dlg.drag_start_pos is None
  assert dlg.dragging_down is False
  assert dlg.dragging_circle is True
  now += dt
  dlg.update(360.0, 125.0, pressed=False, pointer_down=False, dt=dt, now=now)
  for _ in range(30):
    now += dt
    dlg.update(360.0, 125.0, pressed=False, pointer_down=False, dt=dt, now=now)

  # Swiping downward while starting on the circle cancels circle drag once dy > 40.
  now += dt
  dlg.update(440.0, 100.0, pressed=True, pointer_down=True, dt=dt, now=now)
  assert dlg.dragging_circle is True
  now += dt
  dlg.update(440.0, 150.0, pressed=False, pointer_down=True, dt=dt, now=now)
  assert dlg.dragging_down is True
  assert dlg.dragging_circle is False
  # Release before threshold -> bounces back, not dismissed.
  now += dt
  assert dlg.update(440.0, 150.0, pressed=False, pointer_down=False, dt=dt, now=now) is None
  assert dlg.playing_dismiss_animation is False
  for _ in range(40):
    now += dt
    dlg.update(440.0, 150.0, pressed=False, pointer_down=False, dt=dt, now=now)

  # Swipe down past SWIPE_AWAY_THRESHOLD (80) from top area and release -> dismisses cleanly.
  now += dt
  dlg.update(250.0, 40.0, pressed=True, pointer_down=True, dt=dt, now=now)
  now += dt
  dlg.update(250.0, 140.0, pressed=False, pointer_down=True, dt=dt, now=now)
  assert dlg.dragging_down is True
  now += dt
  assert dlg.update(250.0, 140.0, pressed=False, pointer_down=False, dt=dt, now=now) is None
  assert dlg.playing_dismiss_animation is True

  outcome = None
  for _ in range(90):
    now += dt
    outcome = dlg.update(250.0, 140.0, pressed=False, pointer_down=False, dt=dt, now=now)
    if outcome is not None:
      break
  assert outcome == "dismissed"
  assert dlg.active is False


def test_mici_keyboard_typing_layers_caps_backspace_and_swipe_dismiss() -> None:
  from tools.sentry.mici_keyboard_ui import CapsState, MiciInputState

  kb = MiciInputState()
  now = 100.0
  dt = 1.0 / 60.0
  kb.open("", now, hint="email address", minimum_length=0)
  for _ in range(60):
    now += dt
    kb.update(0.0, 0.0, pressed=False, pointer_down=False, dt=dt, now=now)
  assert kb.y_pos == 0.0

  def _tap_key(target_char: str) -> str | None:
    nonlocal now
    found = None
    for row in kb.current_keys:
      for k in row:
        if k.char == target_char:
          found = k
          break
      if found:
        break
    assert found is not None, f"Key {target_char!r} not found in current layout"
    now += dt
    assert kb.update(found.orig_x, found.orig_y, pressed=True, pointer_down=True, dt=dt, now=now) is None
    now += dt
    return kb.update(found.orig_x, found.orig_y, pressed=False, pointer_down=False, dt=dt, now=now)

  def _tap_pos(x: float, y: float) -> str | None:
    nonlocal now
    now += dt
    assert kb.update(x, y, pressed=True, pointer_down=True, dt=dt, now=now) is None
    now += dt
    return kb.update(x, y, pressed=False, pointer_down=False, dt=dt, now=now)

  # Basic typing & moving above keyboard cancels without committing.
  _tap_key("a")
  assert kb.text == "a"
  now += dt
  kb.update(200.0, 140.0, pressed=True, pointer_down=True, dt=dt, now=now)
  now += dt
  kb.update(200.0, 40.0, pressed=False, pointer_down=True, dt=dt, now=now)
  now += dt
  kb.update(200.0, 40.0, pressed=False, pointer_down=False, dt=dt, now=now)
  assert kb.text == "a"

  # Caps cycle: LOWER -> UPPER (auto-returns after 1 char) -> UPPER -> LOCK -> LOWER.
  assert kb.caps_state == CapsState.LOWER
  _tap_pos(kb._caps_key.orig_x, kb._caps_key.orig_y)
  assert kb.caps_state == CapsState.UPPER
  _tap_key("B")
  assert kb.text == "aB"
  assert kb.caps_state == CapsState.LOWER
  _tap_pos(kb._caps_key.orig_x, kb._caps_key.orig_y)
  _tap_pos(kb._caps_key.orig_x, kb._caps_key.orig_y)
  assert kb.caps_state == CapsState.LOCK
  _tap_key("C")
  assert kb.text == "aBC"
  assert kb.caps_state == CapsState.LOCK
  _tap_pos(kb._caps_key.orig_x, kb._caps_key.orig_y)
  assert kb.caps_state == CapsState.LOWER

  # Layer switching: 123 -> '@', '.', #+= -> '_', abc -> letters.
  _tap_key("123")
  _tap_key("@")
  _tap_key(".")
  assert kb.text == "aBC@."
  _tap_key("#+=")
  _tap_key("_")
  assert kb.text == "aBC@._"
  _tap_key("abc")
  assert kb.caps_state == CapsState.LOWER

  # Top-right Backspace tap deletes 1 char; hold > 0.5s auto-repeats.
  _tap_pos(490.0, 30.0)
  assert kb.text == "aBC@."
  now += dt
  kb.update(490.0, 30.0, pressed=True, pointer_down=True, dt=dt, now=now)
  assert kb.text == "aBC@"
  for _ in range(40):
    now += dt
    kb.update(490.0, 30.0, pressed=False, pointer_down=True, dt=dt, now=now)
  kb.update(490.0, 30.0, pressed=False, pointer_down=False, dt=dt, now=now)
  assert len(kb.text) < 4

  # Dragging on the keyboard does NOT trigger swipe-down dismiss.
  now += dt
  kb.update(260.0, 100.0, pressed=True, pointer_down=True, dt=dt, now=now)
  now += dt
  kb.update(260.0, 220.0, pressed=False, pointer_down=True, dt=dt, now=now)
  now += dt
  assert kb.update(260.0, 220.0, pressed=False, pointer_down=False, dt=dt, now=now) is None

  # Top-left Enter tap confirms.
  kb.type_char("x")
  assert _tap_pos(50.0, 30.0) == "confirmed"
  assert kb.active is False

  # Swipe down from top input bar (y < 48, dy > 80) dismisses.
  kb.open("keep@me.com", now, hint="email address", minimum_length=0)
  for _ in range(60):
    now += dt
    kb.update(0.0, 0.0, pressed=False, pointer_down=False, dt=dt, now=now)
  now += dt
  kb.update(260.0, 20.0, pressed=True, pointer_down=True, dt=dt, now=now)
  now += dt
  kb.update(260.0, 130.0, pressed=False, pointer_down=True, dt=dt, now=now)
  now += dt
  kb.update(260.0, 130.0, pressed=False, pointer_down=False, dt=dt, now=now)
  outcome = None
  for _ in range(90):
    now += dt
    outcome = kb.update(260.0, 130.0, pressed=False, pointer_down=False, dt=dt, now=now)
    if outcome is not None:
      break
  assert outcome == "dismissed"
  assert kb.active is False


def test_web_setup_detect_lan_ip_prefers_wifi_and_skips_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
  from tools.sentry import web_setup

  monkeypatch.delenv("SENTRY_SETUP_HOST", raising=False)
  sample_all = "\n".join([
    "1: lo    inet 10.255.255.254/32 brd 10.255.255.254 scope global lo",
    "2: rmnet_data0    inet 100.64.0.5/32 scope global rmnet_data0",
    "3: eth0    inet 172.17.20.65/20 brd 172.17.31.255 scope global eth0",
    "4: wlan0    inet 192.168.1.42/24 brd 192.168.1.255 scope global wlan0",
  ])
  with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=sample_all)):
    assert web_setup._detect_lan_ip(mock=True) == "192.168.1.42"
    assert web_setup._detect_lan_ip(mock=False) == "192.168.1.42"

  sample_no_wifi = "\n".join([
    "1: lo    inet 10.255.255.254/32 brd 10.255.255.254 scope global lo",
    "2: eth0    inet 172.17.20.65/20 brd 172.17.31.255 scope global eth0",
    "3: docker0    inet 172.18.0.1/16 scope global docker0",
  ])
  with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=sample_no_wifi)):
    assert web_setup._detect_lan_ip(mock=True) == "172.17.20.65"

  monkeypatch.setenv("SENTRY_SETUP_HOST", "192.168.50.9")
  assert web_setup._detect_lan_ip(mock=True) == "192.168.50.9"


def test_voltage_guard_grace_recovery_shutdown_and_usb_ignore() -> None:
  from tools.sentry.voltage_guard import VoltageGuard

  guard = VoltageGuard(
    {
      "enabled": True,
      "min_voltage_v": 12.8,
      "sustain_sec": 120.0,
      "startup_grace_sec": 30.0,
      "ignore_below_v": 6.0,
    },
    start_time=0.0,
  )

  # Startup grace ignores low voltage.
  s_grace = guard.update(12.2, now=10.0)
  assert s_grace.should_shutdown is False
  assert s_grace.remaining_sec is None

  # Steady 13.4V OK.
  s_ok = guard.update(13.4, now=40.0)
  assert s_ok.is_low is False and s_ok.should_shutdown is False

  # 5V USB-C bench supply (< 6.0V) is ignored and resets timer.
  assert guard.update(12.4, now=50.0).is_low is True
  s_usb = guard.update(5.1, now=60.0)
  assert s_usb.is_low is False and s_usb.should_shutdown is False and guard.low_since is None

  # Sustained drop below 12.8V counts down and recovers cleanly if voltage rebounds.
  s1 = guard.update(12.4, now=100.0)
  assert s1.is_low is True and s1.remaining_sec == 120.0 and s1.should_shutdown is False
  s2 = guard.update(12.5, now=180.0)
  assert s2.remaining_sec == 40.0 and s2.should_shutdown is False
  s_rec = guard.update(13.2, now=190.0)
  assert s_rec.is_low is False and guard.low_since is None

  # Sustained drop >= 120s triggers clean shutdown.
  assert guard.update(12.3, now=200.0).should_shutdown is False
  assert guard.update(12.3, now=319.0).should_shutdown is False
  s_shut = guard.update(12.3, now=320.0)
  assert s_shut.should_shutdown is True and s_shut.remaining_sec == 0.0


def test_read_supply_voltage_uses_panda_safely_and_mock_shutdown_noop() -> None:
  import sys
  import types
  from tools.sentry import power, voltage_guard

  init_calls = []

  class FakePanda:
    def __init__(self, **kwargs):
      init_calls.append(kwargs)
    def __enter__(self):
      return self
    def __exit__(self, *args):
      return False
    def health(self):
      return {"voltage": 13420}

  fake_mod = types.ModuleType("panda")
  fake_mod.Panda = FakePanda
  with patch.dict(sys.modules, {"panda": fake_mod}):
    v = voltage_guard.read_supply_voltage_v(mock=False)
  assert v == 13.42
  assert init_calls == [{"claim": False, "disable_checks": False, "cli": False}]

  assert voltage_guard.read_supply_voltage_v(mock=True, mock_voltage_v=12.4) == 12.4

  with patch("subprocess.run") as mock_run:
    power.shutdown_device(mock=True)
    mock_run.assert_not_called()


def test_web_setup_save_voltage_guard(tmp_path: Path) -> None:
  import urllib.parse
  import urllib.request
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
  )
  _, display_url = srv.start()
  try:
    form = urllib.parse.urlencode({
      "token": srv.token,
      "enabled": "1",
      "min_voltage_v": "12.9",
      "sustain_sec": "180",
      "send_shutdown_alert": "1",
    }).encode("utf-8")
    req = urllib.request.Request(f"{display_url}/save/voltage", data=form, method="POST")
    with _make_cookie_opener().open(req, timeout=5) as resp:
      body = resp.read().decode("utf-8")
      assert "Voltage guard saved (12.9V for 180s)." in body
    reloaded, _ = config.load_config(tmp_path)
    assert reloaded["voltage_guard"]["enabled"] is True
    assert reloaded["voltage_guard"]["min_voltage_v"] == 12.9
    assert reloaded["voltage_guard"]["sustain_sec"] == 180
    assert reloaded["voltage_guard"]["send_shutdown_alert"] is True
  finally:
    srv.stop()


def test_mici_ui_assets_swipe_and_non_overlapping_rects() -> None:
  from tools.sentry import power, sentry_ui

  icons_root = Path(__file__).resolve().parents[2] / "openpilot" / "selfdrive" / "assets" / "icons_mici"
  for key, rel_path in sentry_ui.MICI_UI_ASSET_RELPATHS.items():
    asset = icons_root / rel_path
    assert asset.is_file(), f"Missing mici asset {key!r}: {asset}"

  # sentry.png must be a real PNG binary bundled inside tools/sentry/ (never an LFS pointer).
  sentry_png = Path(__file__).with_name("sentry.png")
  assert sentry_png.is_file(), f"Missing bundled sentry icon: {sentry_png}"
  assert sentry_png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", "tools/sentry/sentry.png is not a valid PNG binary"

  # Guard against using raylib symbols absent from the minimal raylib_nb bindings.
  import re
  import raylib_nb as rl_mod
  sentry_dir = Path(__file__).resolve().parent
  for ui_file in ("sentry_ui.py", "ui_screens.py", "mici_keyboard_ui.py"):
    src = (sentry_dir / ui_file).read_text(encoding="utf-8")
    missing_attrs = sorted({attr for attr in re.findall(r"\brl\.([A-Za-z_][A-Za-z0-9_]*)", src) if not hasattr(rl_mod, attr)})
    assert not missing_attrs, f"Missing raylib_nb attributes in {ui_file}: {missing_attrs}"

  # Swipe-down-to-dismiss behavior matching NavWidget top zone.
  swipe = sentry_ui.MiciOverlaySwipeState()
  swipe.open(10.0)
  assert swipe.bar_alpha(10.5) == 0.85
  assert swipe.bar_alpha(15.0) == 0.28

  # Short downward drag does not dismiss.
  assert swipe.update(250.0, 12.0, pressed=True, pointer_down=True, now=11.0) is False
  assert swipe.update(250.0, 45.0, pressed=False, pointer_down=True, now=11.1) is False
  assert swipe.update(250.0, 45.0, pressed=False, pointer_down=False, now=11.2) is False

  # Horizontal drag cancels swipe tracking.
  assert swipe.update(250.0, 12.0, pressed=True, pointer_down=True, now=12.0) is False
  assert swipe.update(340.0, 20.0, pressed=False, pointer_down=True, now=12.1) is False
  assert swipe.update(340.0, 130.0, pressed=False, pointer_down=True, now=12.2) is False
  assert swipe.update(340.0, 130.0, pressed=False, pointer_down=False, now=12.3) is False

  # Drag starting in lower screen is ignored.
  assert swipe.update(250.0, 140.0, pressed=True, pointer_down=True, now=13.0) is False
  assert swipe.update(250.0, 220.0, pressed=False, pointer_down=True, now=13.1) is False
  assert swipe.update(250.0, 220.0, pressed=False, pointer_down=False, now=13.2) is False

  # Downward swipe from top zone dismisses on release.
  assert swipe.update(250.0, 12.0, pressed=True, pointer_down=True, now=14.0) is False
  assert swipe.update(250.0, 86.0, pressed=False, pointer_down=True, now=14.1) is False
  assert swipe.bar_alpha(16.0) == 0.85
  assert swipe.update(250.0, 86.0, pressed=False, pointer_down=False, now=14.2) is True

  # Verify all 536x240 rects fit inside screen bounds with zero pairwise overlap.
  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
  )
  ui.width, ui.height = 536, 240
  ui._scale = 1.0

  def _assert_clean_layout(name: str, rects: list) -> None:
    for i, r in enumerate(rects):
      assert r.x >= 0 and r.y >= 0, f"{name}[{i}] negative origin: {r.x}, {r.y}"
      assert r.x + r.width <= ui.width and r.y + r.height <= ui.height, (
        f"{name}[{i}] exceeds bounds: ({r.x}, {r.y}, {r.width}, {r.height})"
      )
      for j in range(i + 1, len(rects)):
        o = rects[j]
        overlap = (
          r.x < o.x + o.width
          and r.x + r.width > o.x
          and r.y < o.y + o.height
          and r.y + r.height > o.y
        )
        assert not overlap, f"{name}[{i}] overlaps {name}[{j}]"

  from tools.sentry import ui_screens

  _assert_clean_layout("main", list(ui_screens.MainScreen.compute_rects(ui)))
  _assert_clean_layout("alerts_menu", list(ui_screens.AlertsMenuScreen.compute_rects(ui)))
  _assert_clean_layout("settings_menu", list(ui_screens.SettingsMenuScreen.compute_rects(ui)))
  _assert_clean_layout("qr", list(ui_screens.QrOverlayScreen.compute_rects(ui)))
  _assert_clean_layout("web_setup", list(ui_screens.WebSetupScreen.compute_rects(ui)))
  email_rects = list(ui_screens.EmailEditorScreen.compute_rects(ui))
  assert len(email_rects) == 6
  _assert_clean_layout("email", email_rects)
  back_r, del_r, prev_r, next_r, _ = ui_screens.GalleryScreen.compute_rects(ui)
  _assert_clean_layout("gallery", [back_r, del_r, prev_r, next_r])


def test_motion_detector_persistence_roi_dark_and_lighting_guards() -> None:
  import numpy as np
  from tools.sentry.motion import MotionDetector

  det = MotionDetector({
    "pixel_diff_threshold": 24,
    "min_changed_pct": 2.5,
    "max_changed_pct": 65.0,
    "global_luma_jump": 18.0,
    "persistence_frames": 2,
    "roi_top_frac": 0.3,
    "min_luma": 12.0,
    "cooldown_sec": 30.0,
  })

  # Base steady frame (180x320 Y-plane, brightness 80).
  base = np.full((180, 320), 80, dtype=np.uint8)
  assert det.process_y_plane("front", base, now=0.0) is None
  assert det.process_y_plane("front", base, now=0.5) is None

  # Dark frame (< min_luma) is skipped and resets baseline.
  dark = np.full((180, 320), 4, dtype=np.uint8)
  assert det.process_y_plane("front", dark, now=1.0) is None
  assert det.process_y_plane("front", base, now=1.5) is None  # re-seeds baseline

  # Sky-only motion above roi_top_frac (rows 0..54) is ignored on "front"...
  sky_move = base.copy()
  sky_move[5:45, 40:200] = 200
  assert det.process_y_plane("front", sky_move, now=2.0) is None
  sky_move2 = base.copy()
  sky_move2[5:45, 80:240] = 200
  assert det.process_y_plane("front", sky_move2, now=2.5) is None

  # ...but detected on "driver" (no sky crop).
  assert det.process_y_plane("driver", base, now=2.0) is None
  assert det.process_y_plane("driver", sky_move, now=2.5) is None  # hit 1
  d_ev = det.process_y_plane("driver", sky_move2, now=3.0)  # hit 2
  assert d_ev is not None and d_ev.camera == "driver"

  # Single-frame ROI blip ignored; 2 consecutive ROI motion frames trigger on "front".
  blip = base.copy()
  blip[90:150, 40:100] = 200
  assert det.process_y_plane("front", blip, now=4.0) is None  # hit 1
  assert det.process_y_plane("front", base, now=4.5) is None  # resets hits

  move1 = base.copy()
  move1[90:150, 60:120] = 200
  move2 = base.copy()
  move2[90:150, 100:160] = 200
  assert det.process_y_plane("front", move1, now=5.0) is None  # hit 1
  ev = det.process_y_plane("front", move2, now=5.5)  # hit 2
  assert ev is not None and ev.camera == "front" and ev.changed_pct >= 2.5

  # Cooldown suppresses immediate re-trigger.
  assert det.process_y_plane("front", move1, now=6.0) is None
  assert det.process_y_plane("front", move2, now=6.5) is None

  # Global brightness / headlight jump is rejected.
  det.reset_baseline("front")
  assert det.process_y_plane("front", base, now=40.0) is None
  bright = np.full((180, 320), 130, dtype=np.uint8)
  assert det.process_y_plane("front", bright, now=40.5) is None
  assert det.process_y_plane("front", base, now=41.0) is None


def test_save_rgb_frames_and_pruning(tmp_path: Path) -> None:
  import numpy as np

  out_dir = tmp_path / "captures"
  cap_cfg = {"output_dir": str(out_dir), "jpeg_quality": 85, "max_storage_mb": 10}
  arr1 = np.full((120, 160, 3), [200, 60, 40], dtype=np.uint8)
  arr2 = np.full((120, 160, 3), [40, 160, 220], dtype=np.uint8)
  saved = capture.save_rgb_frames(cap_cfg, {"front": arr1, "driver": arr2}, reason="motion")
  assert set(saved.keys()) == {"front", "driver"}
  for path in saved.values():
    assert path.is_file()
    with Image.open(path) as img:
      assert img.format == "JPEG"
      assert img.size == (160, 120)

  old_file = out_dir / "19990101_000000_motion_front.jpg"
  old_file.write_bytes(b"\xff\xd8" + b"0" * 4096)
  os.utime(old_file, (1000, 1000))
  removed = capture.prune_captures(out_dir, max_storage_mb=0.001)
  assert removed >= 1
  assert not old_file.exists()


def test_web_setup_save_motion(tmp_path: Path) -> None:
  import urllib.parse
  import urllib.request
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
  )
  _, display_url = srv.start()
  try:
    form = urllib.parse.urlencode({
      "token": srv.token,
      "enabled": "1",
      "arming_delay_sec": "90",
      "arming_sound": "1",
      "patrol_interval_sec": "30",
      "vigilant_window_sec": "45",
      "driver_min_changed_pct": "1.5",
      "driver_persistence_frames": "2",
      "road_min_changed_pct": "7.5",
      "road_persistence_frames": "3",
      "cooldown_sec": "25",
      "min_luma": "15",
    }).encode("utf-8")
    req = urllib.request.Request(f"{display_url}/save/motion", data=form, method="POST")
    with _make_cookie_opener().open(req, timeout=5) as resp:
      body = resp.read().decode("utf-8")
      assert "Motion detection saved (patrol 30s, cabin 1.5%/2f, road 7.5%/3f)." in body
    reloaded, _ = config.load_config(tmp_path)
    assert reloaded["capture"]["arming_delay_sec"] == 90
    assert reloaded["motion"]["enabled"] is True
    assert reloaded["motion"]["patrol_interval_sec"] == 30
    assert reloaded["motion"]["vigilant_window_sec"] == 45
    assert reloaded["motion"]["driver_min_changed_pct"] == 1.5
    assert reloaded["motion"]["driver_persistence_frames"] == 2
    assert reloaded["motion"]["road_min_changed_pct"] == 7.5
    assert reloaded["motion"]["road_persistence_frames"] == 3
    assert reloaded["motion"]["cooldown_sec"] == 25
    assert reloaded["motion"]["min_luma"] == 15

    imu_form = urllib.parse.urlencode({
      "token": srv.token,
      "accel_delta_mps2": "0.9",
      "tilt_delta_deg": "3.2",
    }).encode("utf-8")
    req_imu = urllib.request.Request(f"{display_url}/save/imu", data=imu_form, method="POST")
    with _make_cookie_opener().open(req_imu, timeout=5) as resp:
      body = resp.read().decode("utf-8")
      assert "IMU sensitivity saved (bump 0.9 m/s^2, tilt 3.2 deg)." in body
    reloaded, _ = config.load_config(tmp_path)
    assert reloaded["imu"]["accel_delta_mps2"] == 0.9
    assert reloaded["imu"]["tilt_delta_deg"] == 3.2
  finally:
    srv.stop()


def test_save_gmail_settings_and_device_settings(tmp_path: Path) -> None:
  cfg, cfg_path = config.load_config(tmp_path)
  assert cfg["email"]["enabled"] is False

  # Entering Gmail address auto-configures smtp.gmail.com:587 STARTTLS.
  updated = config.save_gmail_settings(cfg_path, gmail_addr="driver@gmail.com", enabled=True)
  e_cfg = updated["email"]
  assert e_cfg["provider"] == "smtp"
  assert e_cfg["smtp_host"] == "smtp.gmail.com"
  assert e_cfg["smtp_port"] == 587
  assert e_cfg["use_tls"] is True
  assert e_cfg["username"] == "driver@gmail.com"
  assert e_cfg["from_addr"] == "driver@gmail.com"
  assert e_cfg["to_addrs"] == ["driver@gmail.com"]
  assert e_cfg["enabled"] is True

  # Spaces in 16-char Google App Password are stripped cleanly.
  updated = config.save_gmail_settings(cfg_path, app_password="abcd efgh ijkl mnop")
  assert updated["email"]["password"] == "abcdefghijklmnop"
  assert updated["email"]["username"] == "driver@gmail.com"

  # Toggling enabled on a custom provider preserves provider/host/api_key.
  custom = config.deep_merge(config.DEFAULT_CONFIG, updated)
  custom["email"]["provider"] = "resend"
  custom["email"]["api_key"] = "re_test_123"
  custom["email"]["smtp_host"] = "custom.example.com"
  config.write_config_atomic(cfg_path, custom)
  toggled = config.save_gmail_settings(cfg_path, enabled=False)
  assert toggled["email"]["provider"] == "resend"
  assert toggled["email"]["api_key"] == "re_test_123"
  assert toggled["email"]["enabled"] is False

  # Device settings helper persists motion/patrol/voltage with clamping.
  dev = config.save_device_settings(
    cfg_path,
    motion_enabled=False,
    patrol_interval_sec=60,
    voltage_enabled=True,
    min_voltage_v=12.6,
  )
  assert dev["motion"]["enabled"] is False
  assert dev["motion"]["patrol_interval_sec"] == 60
  assert dev["voltage_guard"]["enabled"] is True
  assert dev["voltage_guard"]["min_voltage_v"] == 12.6


def test_motion_detector_separate_driver_and_road_thresholds() -> None:
  import numpy as np
  from tools.sentry.motion import MotionDetector

  det = MotionDetector(config.DEFAULT_CONFIG["motion"])
  base = np.full((180, 320), 80, dtype=np.uint8)

  # Small localized movement (~2% of frame) inside lower ROI.
  small = base.copy()
  small[100:130, 100:138] = 160

  # Cabin (driver) triggers fast in 2 frames at default 1.0% threshold...
  assert det.process_y_plane("driver", base, now=0.0) is None
  assert det.process_y_plane("driver", small, now=0.4) is None
  drv_ev = det.process_y_plane("driver", small, now=0.8)
  assert drv_ev is not None and drv_ev.camera == "driver"

  # ...while identical small movement does NOT trigger road ("front", default 6.0%).
  assert det.process_y_plane("front", base, now=0.0) is None
  assert det.process_y_plane("front", small, now=0.4) is None
  assert det.process_y_plane("front", small, now=0.8) is None
  assert det.process_y_plane("front", small, now=1.2) is None

  # Larger exterior movement (~10% of ROI) needs 3 sustained frames on road camera.
  big = base.copy()
  big[90:150, 80:160] = 160
  det.reset_baseline("front")
  assert det.process_y_plane("front", base, now=2.0) is None
  assert det.process_y_plane("front", big, now=2.4) is None  # hit 1
  assert det.process_y_plane("front", big, now=2.8) is None  # hit 2 (still ignored)
  road_ev = det.process_y_plane("front", big, now=3.2)  # hit 3 -> triggers!
  assert road_ev is not None and road_ev.camera == "front"

  # Hyphenated alert reasons parse with camera label first for clarity in gallery captions.
  assert capture.parse_capture_parts(Path("20261224_123500_cabin-motion_driver.jpg")) == (
    "CABIN CAM | CABIN MOTION",
    "2026-12-24 12:35:00",
  )
  assert capture.parse_capture_parts(Path("20261224_123500_cabin-motion_front.jpg")) == (
    "FRONT CAM | CABIN MOTION",
    "2026-12-24 12:35:00",
  )
  assert capture.parse_capture_parts(Path("20261224_123500_road-motion_front.jpg")) == (
    "FRONT CAM | ROAD MOTION",
    "2026-12-24 12:35:00",
  )


def test_gallery_horizontal_swipe_next_prev_short_and_guards() -> None:
  from tools.sentry.sentry_ui import MiciGallerySwipeState

  gs = MiciGallerySwipeState()

  # Swipe left (next -> +1) in viewport marks last_drag_consumed.
  assert gs.update(360.0, 140.0, pressed=True, pointer_down=True, can_swipe=True) == 0
  assert gs.update(280.0, 142.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.is_dragging is True
  assert gs.drag_dx == -80.0
  assert gs.update(240.0, 142.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.update(240.0, 142.0, pressed=False, pointer_down=False, can_swipe=True) == 1
  assert gs.last_drag_consumed is True
  assert gs.is_dragging is False

  # Swipe right (prev -> -1).
  assert gs.update(140.0, 140.0, pressed=True, pointer_down=True, can_swipe=True) == 0
  assert gs.update(260.0, 145.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.update(260.0, 145.0, pressed=False, pointer_down=False, can_swipe=True) == -1
  assert gs.last_drag_consumed is True

  # Short drag (< 64px) snaps back without stepping.
  assert gs.update(260.0, 140.0, pressed=True, pointer_down=True, can_swipe=True) == 0
  assert gs.update(225.0, 140.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.update(225.0, 140.0, pressed=False, pointer_down=False, can_swipe=True) == 0
  assert gs.last_drag_consumed is True

  # Vertical drag cancels horizontal tracking cleanly.
  assert gs.update(260.0, 100.0, pressed=True, pointer_down=True, can_swipe=True) == 0
  assert gs.update(265.0, 190.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.update(360.0, 190.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.update(360.0, 190.0, pressed=False, pointer_down=False, can_swipe=True) == 0

  # Drag starting in header (y < 54) is ignored (preserves swipe-down NavBar).
  assert gs.update(300.0, 25.0, pressed=True, pointer_down=True, can_swipe=True) == 0
  assert gs.update(120.0, 25.0, pressed=False, pointer_down=True, can_swipe=True) == 0
  assert gs.update(120.0, 25.0, pressed=False, pointer_down=False, can_swipe=True) == 0

  # Single/empty capture list never swipes.
  assert gs.update(360.0, 140.0, pressed=True, pointer_down=True, can_swipe=False) == 0
  assert gs.update(120.0, 140.0, pressed=False, pointer_down=True, can_swipe=False) == 0
  assert gs.update(120.0, 140.0, pressed=False, pointer_down=False, can_swipe=False) == 0


def test_video_encode_roundtrip_and_prime_upload_budget(tmp_path: Path) -> None:
  import numpy as np
  from tools.sentry import video

  if video._find_ffmpeg() is None:
    return

  frames = [np.full((120, 160, 3), [idx * 25 % 255, 100, 180], dtype=np.uint8) for idx in range(8)]
  mp4 = tmp_path / "20261224_124000_bump_front.mp4"
  out = video.encode_rgb_frames_to_mp4(frames, mp4, fps=8, width=160, height=120, crf=28)
  assert out == mp4 and mp4.is_file() and mp4.stat().st_size > 0

  w, h, fps = video._probe_video_meta(mp4)
  assert (w, h) == (160, 120) and 7.0 <= fps <= 9.0

  # Event grouping pairs JPG and MP4 under a single CaptureEvent.
  jpg = mp4.with_suffix(".jpg")
  jpg.write_bytes(b"\xff\xd8" + b"0" * 128)
  events = capture.list_capture_events(tmp_path)
  assert len(events) == 1 and events[0].videos.get("front") == mp4 and events[0].photos.get("front") == jpg

  budget = video.DailyVideoBudget()
  v_cfg = dict(config.DEFAULT_CONFIG["video"])
  v_cfg["max_daily_uploads"] = 1
  v_cfg["max_upload_mb"] = 1.0

  assert video.should_upload_video(v_cfg, "bump", mp4, budget) == (True, "ok")
  assert video.should_upload_video(v_cfg, "cabin-motion", mp4, budget) == (True, "ok")
  assert video.should_upload_video(v_cfg, "road-motion", mp4, budget) == (False, "road_motion_local_only")
  assert video.should_upload_video(v_cfg, "heartbeat", mp4, budget) == (False, "heartbeat_skip")

  # Daily cap enforcement.
  assert budget.record_upload() == 1
  assert video.should_upload_video(v_cfg, "bump", mp4, budget) == (False, "daily_cap_reached")

  # Size limit enforcement.
  v_cfg["max_daily_uploads"] = 10
  v_cfg["max_upload_mb"] = 0.00001
  assert video.should_upload_video(v_cfg, "bump", mp4, budget) == (False, "exceeds_max_upload_mb")


def test_video_ffmpeg_fallback_when_av_missing(tmp_path: Path) -> None:
  import numpy as np
  from tools.sentry import video

  if video._find_ffmpeg() is None:
    return

  frames = [np.full((120, 160, 3), [idx * 25 % 255, 80, 190], dtype=np.uint8) for idx in range(6)]
  mp4 = tmp_path / "ffmpeg_only.mp4"
  player = video.VideoClipPlayer()
  try:
    out = video.encode_rgb_frames_to_mp4(frames, mp4, fps=8, width=160, height=120, crf=28)
    assert out == mp4 and mp4.is_file() and mp4.stat().st_size > 0
    assert player.open(mp4, 330, 186) is True
    raw_rgba = player._read_ffmpeg_frame()
    assert isinstance(raw_rgba, bytes)
    assert len(raw_rgba) == player._dec_w * player._dec_h * 4
  finally:
    player.close()


def test_notifiers_attach_mp4_with_video_mime(tmp_path: Path) -> None:
  from tools.sentry import discord_notifier, email_notifier

  mp4 = tmp_path / "20261224_124000_bump_front.mp4"
  mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42MOCKMP4")

  # Discord sends video/mp4 without embed.image.
  d_cfg = {"enabled": True, "webhook_url": "https://discord.com/api/webhooks/1/tok", "attach_all_cameras": True}
  mock_resp = MagicMock(status_code=204)
  with patch("requests.post", return_value=mock_resp) as mock_post:
    res = discord_notifier.send_discord_alert(d_cfg, {"front": mp4}, reason="bump-video", mock=False)
  assert res["sent"] is True
  _, kwargs = mock_post.call_args
  fname, _, mime = kwargs["files"]["files[0]"]
  assert fname == mp4.name and mime == "video/mp4"
  import json as _json
  payload = _json.loads(kwargs["data"]["payload_json"])
  assert "image" not in payload["embeds"][0]

  # Email SMTP attaches video/mp4.
  e_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "s@example.com",
    "password": "pw",
    "from_addr": "s@example.com",
    "to_addrs": ["d@example.com"],
  }
  fake_smtp = MagicMock()
  fake_smtp.__enter__.return_value = fake_smtp
  with patch("smtplib.SMTP", return_value=fake_smtp) as mock_smtp_cls:
    res_e = email_notifier.send_email_alert(e_cfg, {"front": mp4}, reason="bump-video", mock=False)
  assert res_e["sent"] is True
  assert mock_smtp_cls.call_args.kwargs.get("timeout") == 240.0
  import email as _email_mod
  import email.policy as _email_policy
  sent_msg = _email_mod.message_from_bytes(fake_smtp.sendmail.call_args.args[2], policy=_email_policy.default)
  parts = list(sent_msg.iter_attachments())
  assert len(parts) == 1 and parts[0].get_content_type() == "video/mp4"


def test_web_setup_save_video_and_media_download(tmp_path: Path) -> None:
  import urllib.error
  import urllib.parse
  import urllib.request
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  out_dir = Path(cfg["capture"]["output_dir"])
  mp4 = out_dir / "20261224_124000_bump_front.mp4"
  mp4.write_bytes(b"FAKE_MP4_BYTES")

  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
  )
  _, display_url = srv.start()
  try:
    form = urllib.parse.urlencode({
      "token": srv.token,
      "enabled": "1",
      "duration_sec": "12",
      "fps": "10",
      "max_daily_uploads": "8",
      "upload_on_high_priority": "1",
    }).encode("utf-8")
    req = urllib.request.Request(f"{display_url}/save/video", data=form, method="POST")
    with _make_cookie_opener().open(req, timeout=5) as resp:
      body = resp.read().decode("utf-8")
      assert "Video settings saved (12s @ 10fps, cap 8/day)." in body
      assert mp4.name in body
    reloaded, _ = config.load_config(tmp_path)
    assert reloaded["video"]["duration_sec"] == 12
    assert reloaded["video"]["fps"] == 10
    assert reloaded["video"]["max_daily_uploads"] == 8
    assert reloaded["video"]["upload_on_high_priority"] is True
    assert reloaded["video"]["upload_on_road_motion"] is False

    # Valid authenticated download returns video/mp4 bytes.
    with urllib.request.urlopen(f"{display_url}/media/{mp4.name}?k={srv.token}", timeout=5) as resp:
      assert resp.status == 200
      assert resp.headers.get("Content-Type") == "video/mp4"
      assert resp.read() == b"FAKE_MP4_BYTES"

    # Missing/bad token rejected with 403.
    with pytest.raises(urllib.error.HTTPError) as exc_403:
      urllib.request.urlopen(f"{display_url}/media/{mp4.name}?k=wrong", timeout=5)
    assert exc_403.value.code == 403

    # Path traversal rejected with 400.
    with pytest.raises(urllib.error.HTTPError) as exc_400:
      urllib.request.urlopen(f"{display_url}/media/..%2Fconfig.json?k={srv.token}", timeout=5)
    assert exc_400.value.code == 400
  finally:
    srv.stop()


def test_arming_countdown_suppresses_motion_and_imu_until_armed(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  assert config.DEFAULT_CONFIG["capture"]["arming_delay_sec"] == 90
  cfg, cfg_path = config.load_config(tmp_path)

  # AGNOS uses the full 90s default for both arming countdown and IMU grace.
  ctrl_real = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=False)
  assert ctrl_real.state.snapshot().arming_remaining_sec > 80.0
  assert ctrl_real.imu.detector.startup_grace_sec >= 90.0

  # WSL mock uses the same full 90s default; arm_now() arms immediately and plays chime if enabled.
  ctrl_mock = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  rem = ctrl_mock.state.snapshot().arming_remaining_sec
  assert rem > 80.0
  with patch("tools.sentry.sentry_main.play_armed_chime") as mock_chime:
    ctrl_mock.arm_now()
    time.sleep(0.05)
    mock_chime.assert_called_once()
  assert ctrl_mock.state.snapshot().arming_remaining_sec == 0.0
  assert ctrl_mock.imu.detector.startup_grace_sec == 0.0

  cfg_silent = config.deep_merge(config.DEFAULT_CONFIG, cfg)
  cfg_silent["power_and_ui"]["arming_sound"] = False
  ctrl_silent = sentry_main.SentryController(cfg_silent, cfg_path=cfg_path, mock=True)
  with patch("tools.sentry.sentry_main.play_armed_chime") as mock_chime_off:
    ctrl_silent.arm_now()
    time.sleep(0.05)
    mock_chime_off.assert_not_called()


def test_play_armed_chime_uses_engage_wav_and_restores_amp() -> None:
  import sys
  import types
  from tools.sentry import power

  wav_path = Path(__file__).resolve().parents[2] / "openpilot" / "selfdrive" / "assets" / "sounds" / "engage.wav"
  assert wav_path.is_file()

  play_calls = []
  fake_sd = types.ModuleType("sounddevice")
  fake_sd.play = lambda samples, samplerate, blocking: play_calls.append((samples, samplerate, blocking))

  amp_calls = []
  class _FakeAmp:
    def set_global_shutdown(self, amp_disabled: bool) -> None:
      amp_calls.append(amp_disabled)

  fake_hw = types.SimpleNamespace(amplifier=_FakeAmp())
  fake_hw_mod = types.ModuleType("openpilot.common.hardware")
  fake_hw_mod.HARDWARE = fake_hw

  with patch.dict(sys.modules, {"sounddevice": fake_sd, "openpilot.common.hardware": fake_hw_mod}):
    ok = power.play_armed_chime(volume=0.5, mock=False)
  assert ok is True
  assert len(play_calls) == 1
  samples, rate, blocking = play_calls[0]
  assert rate == 48000 and blocking is True
  assert float(abs(samples).max()) <= 0.5001
  assert amp_calls == [False, True]

  # Missing sounddevice + missing CLI players returns False gracefully.
  with patch.dict(sys.modules, {"sounddevice": None}), patch("shutil.which", return_value=None):
    assert power.play_armed_chime(volume=0.5, mock=True) is False


def test_get_network_status_detects_comma4_ppp0(tmp_path: Path) -> None:
  from tools.sentry import power

  net_root = tmp_path / "net"
  ppp = net_root / "ppp0"
  ppp.mkdir(parents=True)
  (ppp / "operstate").write_text("unknown\n", encoding="utf-8")

  # Uses in-process ioctl check with zero subprocess forks.
  with patch("subprocess.run", side_effect=AssertionError("must not fork ip")), \
       patch("tools.sentry.power._iface_has_ipv4", return_value=True):
    assert power.get_network_status(mock=False, net_root=net_root) == "LTE: Connected"

  with patch("subprocess.run", side_effect=AssertionError("must not fork ip")), \
       patch("tools.sentry.power._iface_has_ipv4", return_value=False):
    assert power.get_network_status(mock=False, net_root=net_root) == "LTE: Standby"

  # wwan0 remains supported alongside ppp0.
  wwan = net_root / "wwan0"
  wwan.mkdir(parents=True)
  (wwan / "operstate").write_text("up\n", encoding="utf-8")
  with patch("subprocess.run", side_effect=AssertionError("must not fork ip")), \
       patch("tools.sentry.power._iface_has_ipv4", side_effect=lambda name: name == "wwan0"):
    assert power.get_network_status(mock=False, net_root=net_root) == "LTE: Connected"


def test_athenad_process_and_web_setup_toggle(tmp_path: Path) -> None:
  import sys
  import urllib.parse
  import urllib.request
  from tools.sentry import power, web_setup

  assert config.DEFAULT_CONFIG["power_and_ui"]["enable_athenad"] is True

  # 12.2V, 12.0V, and 11.8V presets are present in SettingsMenuScreen voltage guard cycle.
  ui_src = Path(__file__).with_name("ui_screens.py").read_text(encoding="utf-8")
  assert "(True, 12.2)" in ui_src and "(True, 12.0)" in ui_src and "(True, 11.8)" in ui_src

  # Mock mode never spawns athenad.
  with patch("subprocess.Popen") as mock_popen:
    ap_mock = power.AthenadProcess(mock=True)
    assert ap_mock.sync(True) is False
    mock_popen.assert_not_called()

  # Real mode spawns and terminates cleanly.
  fake_root = tmp_path / "repo"
  athenad_py = fake_root / "openpilot" / "system" / "athena" / "athenad.py"
  athenad_py.parent.mkdir(parents=True)
  athenad_py.write_text("# stub\n", encoding="utf-8")

  fake_proc = MagicMock(pid=4242)
  fake_proc.poll.return_value = None
  with patch("subprocess.Popen", return_value=fake_proc) as mock_popen, patch("os.killpg") as mock_killpg, patch("os.getpgid", return_value=4242):
    ap = power.AthenadProcess(mock=False, repo_root=fake_root, restart_backoff_sec=1.0)
    assert ap.sync(True) is True
    assert ap.is_running is True
    args, kwargs = mock_popen.call_args
    assert args[0] == [sys.executable, "-m", "openpilot.system.athena.athenad"]
    assert kwargs.get("start_new_session") is True
    ap.sync(False)
    assert ap.is_running is False
    assert mock_killpg.called

  # Phone Setup form persists enable_athenad toggle.
  cfg_path = tmp_path / "config.json"
  cfg_data = config.deep_merge(config.DEFAULT_CONFIG, {})
  config.write_config_atomic(cfg_path, cfg_data)
  state = {"cfg": cfg_data}
  srv = web_setup.SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda new_cfg: state.__setitem__("cfg", new_cfg),
    on_test_channel=lambda _ch: {"sent": True},
    mock=True,
  )
  full_url, _ = srv.start()
  try:
    base = full_url.split("/?")[0]
    token = urllib.parse.parse_qs(urllib.parse.urlparse(full_url).query)["k"][0]
    for flag, expected in (("1", True), ("", False)):
      payload = {"token": token, "enabled": "1", "arming_delay_sec": "90", "arming_sound": "1", "patrol_interval_sec": "30", "vigilant_window_sec": "45"}
      if flag:
        payload["enable_athenad"] = flag
      req = urllib.request.Request(f"{base}/save/motion", data=urllib.parse.urlencode(payload).encode("utf-8"), method="POST")
      with _make_cookie_opener().open(req, timeout=5) as resp:
        assert resp.status == 200
      reloaded, _ = config.load_config(tmp_path)
      assert reloaded["power_and_ui"]["enable_athenad"] is expected
  finally:
    srv.stop()


def test_apply_power_saving_handles_debugfs_permission_error() -> None:
  from tools.sentry import power

  real_exists = Path.exists

  def _fake_exists(self: Path) -> bool:
    if str(self) == "/sys/kernel/debug/msm_vidc/clock_scaling":
      raise PermissionError(13, "Permission denied", str(self))
    return real_exists(self)

  cfg = {"disable_wifi": False, "disable_bluetooth": False, "offline_big_cores": False, "cpu_governor": ""}
  with (
    patch.object(Path, "exists", _fake_exists),
    patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="vidc=Y\n")) as mock_run_ok,
  ):
    res_ok = power.apply_power_saving(cfg, mock=False)
  assert res_ok["vidc"] == "auto"
  assert mock_run_ok.call_count == 1  # Single batched sudo call.

  with (
    patch.object(Path, "exists", _fake_exists),
    patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="")) as mock_run_miss,
  ):
    res_missing = power.apply_power_saving(cfg, mock=False)
  assert res_missing["vidc"] == "n/a"
  assert mock_run_miss.call_count == 1


def test_touch_poller_uses_touch_position_and_latches_fast_tap() -> None:
  import raylib_nb as rl_mod
  from tools.sentry import sentry_ui

  poller = sentry_ui._TouchPoller()

  # Simulate a fast tap (press at (460, 180) then release at (0, 0) before UI consumes).
  with (
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(460.0, 180.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=True),
    patch.object(rl_mod, "is_mouse_button_released", return_value=False),
    patch.object(rl_mod, "is_mouse_button_down", return_value=True),
  ):
    poller._sample_once()

  with (
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=False),
    patch.object(rl_mod, "is_mouse_button_released", return_value=True),
    patch.object(rl_mod, "is_mouse_button_down", return_value=False),
  ):
    poller._sample_once()

  pos, clicked, down, released = poller.consume()
  assert (float(pos.x), float(pos.y)) == (460.0, 180.0)
  assert clicked is True and down is False and released is True

  # Subsequent consume clears latched press/release.
  pos2, clicked2, down2, released2 = poller.consume()
  assert (float(pos2.x), float(pos2.y)) == (0.0, 0.0)
  assert clicked2 is False and down2 is False and released2 is False


def test_touch_poller_preserves_last_position_on_multiframe_release() -> None:
  import raylib_nb as rl_mod
  from tools.sentry import sentry_ui

  poller = sentry_ui._TouchPoller()

  # Frame 1: finger down at (28, 145).
  with (
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(28.0, 145.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=True),
    patch.object(rl_mod, "is_mouse_button_released", return_value=False),
    patch.object(rl_mod, "is_mouse_button_down", return_value=True),
  ):
    poller._sample_once()

  pos1, clicked1, down1, released1 = poller.consume()
  assert (float(pos1.x), float(pos1.y)) == (28.0, 145.0)
  assert clicked1 is True and down1 is True and released1 is False

  # Frame 2: finger held/shifted slightly to (30, 148).
  with (
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(30.0, 148.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=False),
    patch.object(rl_mod, "is_mouse_button_released", return_value=False),
    patch.object(rl_mod, "is_mouse_button_down", return_value=True),
  ):
    poller._sample_once()

  pos2, clicked2, down2, released2 = poller.consume()
  assert (float(pos2.x), float(pos2.y)) == (30.0, 148.0)
  assert clicked2 is False and down2 is True and released2 is False

  # Frame 3: evdev release reports (0, 0), followed by an extra idle tick before UI consumes.
  with (
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=False),
    patch.object(rl_mod, "is_mouse_button_released", return_value=True),
    patch.object(rl_mod, "is_mouse_button_down", return_value=False),
  ):
    poller._sample_once()

  with (
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=False),
    patch.object(rl_mod, "is_mouse_button_released", return_value=False),
    patch.object(rl_mod, "is_mouse_button_down", return_value=False),
  ):
    poller._sample_once()

  pos3, clicked3, down3, released3 = poller.consume()
  assert (float(pos3.x), float(pos3.y)) == (30.0, 148.0)
  assert clicked3 is False and down3 is False and released3 is True

  # Frame 4: idle frame returns (0, 0).
  pos4, clicked4, down4, released4 = poller.consume()
  assert (float(pos4.x), float(pos4.y)) == (0.0, 0.0)
  assert clicked4 is False and down4 is False and released4 is False


def test_gallery_slide_to_confirm_delete_and_hitbox(tmp_path: Path) -> None:
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui

  jpg = tmp_path / "20261224_170000_bump_front.jpg"
  mp4 = tmp_path / "20261224_170000_bump_front.mp4"
  jpg.write_bytes(b"\xff\xd8" + b"0" * 64)
  mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(initial_captures=1),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    captures_dir=tmp_path,
  )
  ui._open_gallery()

  # Edge-to-edge hitboxes cover top corners and left/right nav edges without overlap.
  back_hit, del_hit, prev_hit, next_hit = sentry_ui.GalleryScreen.compute_hit_rects(ui)
  assert rl_mod.check_collision_point_rec(rl_mod.Vector2(530.0, 6.0), del_hit)
  assert rl_mod.check_collision_point_rec(rl_mod.Vector2(495.0, 29.0), del_hit)
  assert rl_mod.check_collision_point_rec(rl_mod.Vector2(4.0, 145.0), prev_hit)
  assert rl_mod.check_collision_point_rec(rl_mod.Vector2(532.0, 145.0), next_hit)
  assert not rl_mod.check_collision_recs(back_hit, prev_hit)
  assert not rl_mod.check_collision_recs(del_hit, next_hit)

  # Swipe-down dismiss cancels delete without touching files.
  dt = 1.0 / 60.0
  ui._open_confirm_delete()
  assert ui.has_screen("delete_confirm") is True
  now = time.monotonic()
  dlg = ui._delete_confirm_screen.dialog
  for _ in range(60):
    now += dt
    dlg.update(0.0, 0.0, pressed=False, pointer_down=False, dt=dt, now=now)
  now += dt
  dlg.update(260.0, 20.0, pressed=True, pointer_down=True, dt=dt, now=now)
  now += dt
  dlg.update(260.0, 180.0, pressed=False, pointer_down=True, dt=dt, now=now)
  now += dt
  dlg.update(260.0, 220.0, pressed=False, pointer_down=False, dt=dt, now=now)
  outcome = None
  for _ in range(90):
    now += dt
    outcome = dlg.update(260.0, 220.0, pressed=False, pointer_down=False, dt=dt, now=now)
    if outcome is not None:
      break
  assert outcome == "dismissed"
  ui._close_confirm_delete()
  assert ui.has_screen("delete_confirm") is False
  assert jpg.is_file() and mp4.is_file()

  # Slide-left confirm deletes both JPG and paired MP4.
  ui._open_confirm_delete()
  now2 = time.monotonic()
  dlg2 = ui._delete_confirm_screen.dialog
  for _ in range(60):
    now2 += dt
    dlg2.update(0.0, 0.0, pressed=False, pointer_down=False, dt=dt, now=now2)
  now2 += dt
  dlg2.update(440.0, 120.0, pressed=True, pointer_down=True, dt=dt, now=now2)
  now2 += dt
  dlg2.update(100.0, 120.0, pressed=False, pointer_down=True, dt=dt, now=now2)
  now2 += dt
  dlg2.update(100.0, 120.0, pressed=False, pointer_down=False, dt=dt, now=now2)
  outcome2 = None
  for _ in range(90):
    now2 += dt
    outcome2 = dlg2.update(100.0, 120.0, pressed=False, pointer_down=False, dt=dt, now=now2)
    if outcome2 is not None:
      break
  assert outcome2 == "confirmed"
  ui._gallery_screen.delete_current(ui)
  assert ui.has_screen("delete_confirm") is False
  assert not jpg.exists() and not mp4.exists()


def test_linked_capture_events_grouping_and_delete(tmp_path: Path) -> None:
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui

  # Event 1 (older): tilt -> primary is front, linked is driver.
  t_f_jpg = tmp_path / "20261226_100000_tilt_front.jpg"
  t_d_jpg = tmp_path / "20261226_100000_tilt_driver.jpg"
  t_f_mp4 = tmp_path / "20261226_100000_tilt_front.mp4"
  t_d_mp4 = tmp_path / "20261226_100000_tilt_driver.mp4"
  # Event 2 (newer): cabin-motion -> primary is driver, linked is front.
  c_f_jpg = tmp_path / "20261226_100500_cabin-motion_front.jpg"
  c_d_jpg = tmp_path / "20261226_100500_cabin-motion_driver.jpg"
  c_f_mp4 = tmp_path / "20261226_100500_cabin-motion_front.mp4"
  c_d_mp4 = tmp_path / "20261226_100500_cabin-motion_driver.mp4"
  for p in (t_f_jpg, t_d_jpg, c_f_jpg, c_d_jpg):
    p.write_bytes(b"\xff\xd8" + b"0" * 64)
  for p in (t_f_mp4, t_d_mp4, c_f_mp4, c_d_mp4):
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42")

  events = capture.list_capture_events(tmp_path)
  assert len(events) == 2
  assert capture.count_capture_events(tmp_path) == 2

  ev_new, ev_old = events[0], events[1]
  assert ev_new.reason == "cabin-motion"
  assert ev_new.primary_camera == "driver"
  assert ev_new.cameras == ["driver", "front"]
  assert ev_new.is_linked("driver") is False
  assert ev_new.is_linked("front") is True
  assert "(LINKED)" in ev_new.headline("front")
  assert "(LINKED)" not in ev_new.headline("driver")

  assert ev_old.reason == "tilt"
  assert ev_old.primary_camera == "front"
  assert ev_old.cameras == ["front", "driver"]
  assert ev_old.is_linked("front") is False
  assert ev_old.is_linked("driver") is True

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(initial_captures=2),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    captures_dir=tmp_path,
  )
  ui._open_gallery()
  ev, cam, photo, vid = ui._gallery_screen.current_event_and_media()
  assert ev is not None and cam == "driver" and photo == c_d_jpg and vid == c_d_mp4

  # Bottom-center camera toggle pill does not overlap left/right nav strips.
  _, _, prev_hit, next_hit = sentry_ui.GalleryScreen.compute_hit_rects(ui)
  _, pill_hit = sentry_ui.GalleryScreen.compute_cam_pill_rect(ui)
  assert not rl_mod.check_collision_recs(pill_hit, prev_hit)
  assert not rl_mod.check_collision_recs(pill_hit, next_hit)

  ui._gallery_screen.toggle_camera()
  ev2, cam2, photo2, vid2 = ui._gallery_screen.current_event_and_media()
  assert ev2 is not None and cam2 == "front" and photo2 == c_f_jpg and vid2 == c_f_mp4

  # Deleting current event removes all 4 files (primary + linked photos and videos).
  ui._gallery_screen.delete_current(ui)
  assert not c_f_jpg.exists() and not c_d_jpg.exists()
  assert not c_f_mp4.exists() and not c_d_mp4.exists()
  assert t_f_jpg.is_file() and t_d_jpg.is_file() and t_f_mp4.is_file() and t_d_mp4.is_file()


def test_record_event_clips_records_both_cameras_in_mock(tmp_path: Path) -> None:
  from tools.sentry import video

  j_front = tmp_path / "20261226_110000_bump_front.jpg"
  j_driver = tmp_path / "20261226_110000_bump_driver.jpg"
  j_front.write_bytes(b"\xff\xd8FRONT")
  j_driver.write_bytes(b"\xff\xd8DRIVER")

  cap_cfg = {"output_dir": str(tmp_path), "cameras": ["front", "driver"], "max_storage_mb": 100}
  vid_cfg = {"duration_sec": 2, "fps": 4, "width": 320, "height": 180, "crf": 30}
  clips = video.record_event_clips(
    video_cfg=vid_cfg,
    capture_cfg=cap_cfg,
    mock=True,
    reason="bump",
    cameras=["front", "driver"],
    paired_jpgs={"front": j_front, "driver": j_driver},
  )

  assert set(clips.keys()) == {"front", "driver"}
  assert clips["front"] == j_front.with_suffix(".mp4") and clips["front"].stat().st_size > 1000
  assert clips["driver"] == j_driver.with_suffix(".mp4") and clips["driver"].stat().st_size > 1000


def _write_dual_event(out_dir: Path, stamp: str, reason: str = "bump") -> list[Path]:
  paths = [
    out_dir / f"{stamp}_{reason}_front.jpg",
    out_dir / f"{stamp}_{reason}_driver.jpg",
    out_dir / f"{stamp}_{reason}_front.mp4",
    out_dir / f"{stamp}_{reason}_driver.mp4",
  ]
  for p in paths:
    p.write_bytes(b"\xff\xd8" if p.suffix == ".jpg" else b"\x00\x00\x00\x18ftypmp42")
  return paths


def test_delete_retention_policies_and_bulk_delete(tmp_path: Path) -> None:
  now = time.mktime((2026, 12, 26, 15, 0, 0, 0, 0, -1))
  f_today = _write_dual_event(tmp_path, "20261226_100000", "bump")
  f_yest = _write_dual_event(tmp_path, "20261225_180000", "tilt")  # 21h ago (before today midnight)
  f_4d = _write_dual_event(tmp_path, "20261222_120000", "road-motion")
  f_10d = _write_dual_event(tmp_path, "20261216_120000", "cabin-motion")

  events = capture.list_capture_events(tmp_path)
  assert len(events) == 4
  assert len(capture.select_events_to_delete(events, "30d", now=now)) == 0
  assert len(capture.select_events_to_delete(events, "7d", now=now)) == 1
  assert len(capture.select_events_to_delete(events, "3d", now=now)) == 2
  assert len(capture.select_events_to_delete(events, "1d", now=now)) == 2
  assert len(capture.select_events_to_delete(events, "today", now=now)) == 3
  assert len(capture.select_events_to_delete(events, "all", now=now)) == 4

  with pytest.raises(ValueError):
    capture.select_events_to_delete(events, "invalid", now=now)

  # Delete older than 1 week -> removes only 10d event (4 files).
  del_ev, del_files = capture.delete_capture_events(tmp_path, "7d", now=now)
  assert (del_ev, del_files) == (1, 4)
  assert all(not p.exists() for p in f_10d)
  assert all(p.is_file() for p in f_4d + f_yest + f_today)

  # Delete all except today -> removes 4d and yesterday events (8 files), keeps today.
  del_ev2, del_files2 = capture.delete_capture_events(tmp_path, "today", now=now)
  assert (del_ev2, del_files2) == (2, 8)
  assert all(not p.exists() for p in f_4d + f_yest)
  assert all(p.is_file() for p in f_today)

  # Delete all -> removes today.
  del_ev3, del_files3 = capture.delete_capture_events(tmp_path, "all", now=now)
  assert (del_ev3, del_files3) == (1, 4)
  assert capture.list_capture_events(tmp_path) == []


def test_gallery_configurable_delete_menu_slider_and_bulk_confirm(tmp_path: Path) -> None:
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui

  now = time.mktime((2026, 12, 26, 15, 0, 0, 0, 0, -1))
  f_today = _write_dual_event(tmp_path, "20261226_100000", "bump")
  f_4d = _write_dual_event(tmp_path, "20261222_120000", "tilt")
  f_10d = _write_dual_event(tmp_path, "20261216_120000", "cabin-motion")

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(initial_captures=3),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    captures_dir=tmp_path,
  )
  ui._open_gallery()
  ui._open_delete_menu()
  assert ui.has_screen("delete_menu") is True

  # All hitboxes stay inside 536x240 and do not overlap.
  _, back_hit, _, this_hit, _, minus_hit, _, plus_hit, track_r, slider_hit, _, action_hit = sentry_ui.DeleteMenuScreen.compute_rects(ui)
  hits = [back_hit, this_hit, minus_hit, slider_hit, plus_hit, action_hit]
  for r in hits:
    assert r.x >= 0 and r.y >= 0
    assert r.x + r.width <= ui.width + 0.01
    assert r.y + r.height <= ui.height + 0.01
  for i in range(len(hits)):
    for j in range(i + 1, len(hits)):
      assert not rl_mod.check_collision_recs(hits[i], hits[j])

  # Slider mapping hits both extremes and middle.
  ui._delete_menu_screen.set_stop_from_x(ui, track_r.x)
  assert capture.DELETE_RETENTION_STOPS[ui._delete_menu_screen.stop_idx].key == "all"
  ui._delete_menu_screen.set_stop_from_x(ui, track_r.x + track_r.width)
  assert capture.DELETE_RETENTION_STOPS[ui._delete_menu_screen.stop_idx].key == "30d"

  # 30d matches 0 events -> cannot open bulk confirm.
  stop_30d, del_30d, keep_30d, total_30d = ui._delete_menu_screen.preview(ui._gallery_screen, now=now)
  assert (stop_30d.key, del_30d, keep_30d, total_30d) == ("30d", 0, 3, 3)
  assert ui._open_bulk_confirm_delete(now=now) is False
  assert ui.has_screen("delete_confirm") is False

  # Step left twice (30d -> 14d -> 7d) -> deletes only 10d event.
  ui._delete_menu_screen.step_stop(-2)
  stop_7d, del_7d, keep_7d, total_7d = ui._delete_menu_screen.preview(ui._gallery_screen, now=now)
  assert (stop_7d.key, del_7d, keep_7d, total_7d) == ("7d", 1, 2, 3)
  assert ui._open_bulk_confirm_delete(now=now) is True
  assert ui.has_screen("delete_confirm") is True and ui._delete_confirm_screen.mode == "bulk"

  deleted = ui._delete_confirm_screen.execute(ui, now=now)
  assert deleted == 1
  assert ui.has_screen("delete_confirm") is False and ui.has_screen("delete_menu") is False
  assert ui.state.snapshot().capture_count == 2
  assert all(not p.exists() for p in f_10d)
  assert all(p.is_file() for p in f_4d + f_today)


def test_web_setup_bulk_delete_captures(tmp_path: Path) -> None:
  import urllib.error
  import urllib.parse
  import urllib.request
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  out_dir = Path(cfg["capture"]["output_dir"])
  now = time.time()
  stamp_today = time.strftime("%Y%m%d_%H%M%S", time.localtime(now - 60))
  stamp_old = time.strftime("%Y%m%d_%H%M%S", time.localtime(now - 10 * 86400))
  f_today = _write_dual_event(out_dir, stamp_today, "bump")
  f_old = _write_dual_event(out_dir, stamp_old, "tilt")

  counts: list[int] = []
  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
    on_captures_changed=counts.append,
  )
  full_url, display_url = srv.start()
  opener = _make_cookie_opener()
  try:
    with opener.open(full_url, timeout=5) as resp:
      html_body = resp.read().decode("utf-8")
      assert 'action="/delete/captures"' in html_body
      assert 'id="del_slider"' in html_body
      assert "Delete all except last week" in html_body

    # Bad token rejected with 403.
    bad_form = urllib.parse.urlencode({"token": "wrong", "policy": "all"}).encode("utf-8")
    with pytest.raises(urllib.error.HTTPError) as exc_403:
      urllib.request.urlopen(urllib.request.Request(f"{display_url}/delete/captures", data=bad_form, method="POST"), timeout=5)
    assert exc_403.value.code == 403

    # Delete older than 1 week keeps today's event.
    form_7d = urllib.parse.urlencode({"token": srv.token, "policy": "7d"}).encode("utf-8")
    with opener.open(urllib.request.Request(f"{display_url}/delete/captures", data=form_7d, method="POST"), timeout=5) as resp:
      body_7d = resp.read().decode("utf-8")
      assert "Deleted 1 event(s) (4 file(s))." in body_7d
    assert all(not p.exists() for p in f_old)
    assert all(p.is_file() for p in f_today)
    assert counts == [1]

    # Delete all removes remaining event.
    form_all = urllib.parse.urlencode({"token": srv.token, "policy": "all"}).encode("utf-8")
    with opener.open(urllib.request.Request(f"{display_url}/delete/captures", data=form_all, method="POST"), timeout=5) as resp:
      body_all = resp.read().decode("utf-8")
      assert "Deleted 1 event(s) (4 file(s))." in body_all
    assert all(not p.exists() for p in f_today)
    assert counts == [1, 0]
  finally:
    srv.stop()


def test_auto_retention_and_whole_event_storage_pruning(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  assert config.DEFAULT_CONFIG["capture"]["retention_days"] == 14
  cfg, cfg_path = config.load_config(tmp_path)
  out_dir = Path(cfg["capture"]["output_dir"])
  now = time.mktime((2026, 12, 26, 15, 0, 0, 0, 0, -1))
  f_today = _write_dual_event(out_dir, "20261226_100000", "bump")
  f_5d = _write_dual_event(out_dir, "20261221_120000", "tilt")
  f_20d = _write_dual_event(out_dir, "20261206_120000", "cabin-motion")

  # Make mtimes match event ages so newest-first order is deterministic.
  for p in f_20d:
    os.utime(p, (now - 20 * 86400, now - 20 * 86400))
  for p in f_5d:
    os.utime(p, (now - 5 * 86400, now - 5 * 86400))
  for p in f_today:
    os.utime(p, (now - 5 * 3600, now - 5 * 3600))

  # Layer 1: age-based retention removes only the 20d event (all 4 files).
  removed_age = capture.prune_captures(out_dir, max_storage_mb=1024, retention_days=14, now=now)
  assert removed_age == 4
  assert all(not p.exists() for p in f_20d)
  assert all(p.is_file() for p in f_5d + f_today)

  # Controller sweep removes expired events and refreshes UI capture count.
  f_16d = _write_dual_event(out_dir, "20261210_120000", "road-motion")
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  assert ctrl.run_retention_sweep(now=now) == 4
  assert all(not p.exists() for p in f_16d)
  assert ctrl.state.snapshot().capture_count == 2

  # Layer 2: size-cap pruning removes the entire oldest event (all 4 files) and preserves the whole newest event.
  removed_size = capture.prune_captures(out_dir, max_storage_mb=0.00001, retention_days=0, now=now)
  assert removed_size == 4
  assert all(not p.exists() for p in f_5d)
  assert all(p.is_file() for p in f_today)


def test_device_settings_and_web_setup_save_storage_retention(tmp_path: Path) -> None:
  import urllib.error
  import urllib.parse
  import urllib.request
  from tools.sentry import sentry_main
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  out_dir = Path(cfg["capture"]["output_dir"])
  f_old = _write_dual_event(out_dir, "20200101_120000", "tilt")

  dev_7 = config.save_device_settings(cfg_path, retention_days=7)
  assert dev_7["capture"]["retention_days"] == 7
  dev_0 = config.save_device_settings(cfg_path, retention_days=0)
  assert dev_0["capture"]["retention_days"] == 0

  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  assert ctrl.get_settings_ui_state()["retention_days"] == 14
  updated_ui = ctrl.update_device_settings(retention_days=3)
  assert updated_ui["retention_days"] == 3
  # Changing retention on device must not delete files immediately mid-cycle.
  assert all(p.is_file() for p in f_old)

  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
  )
  full_url, display_url = srv.start()
  opener = _make_cookie_opener()
  try:
    with opener.open(full_url, timeout=5) as resp:
      html_body = resp.read().decode("utf-8")
      assert 'action="/save/storage"' in html_body
      assert 'name="retention_days"' in html_body

    bad_form = urllib.parse.urlencode({"token": "wrong", "retention_days": "7", "max_storage_mb": "512"}).encode("utf-8")
    with pytest.raises(urllib.error.HTTPError) as exc_403:
      urllib.request.urlopen(urllib.request.Request(f"{display_url}/save/storage", data=bad_form, method="POST"), timeout=5)
    assert exc_403.value.code == 403

    form = urllib.parse.urlencode({"token": srv.token, "retention_days": "7", "max_storage_mb": "512"}).encode("utf-8")
    with opener.open(urllib.request.Request(f"{display_url}/save/storage", data=form, method="POST"), timeout=5) as resp:
      body = resp.read().decode("utf-8")
      assert "Storage settings saved (auto-delete after 7d, cap 512 MB)." in body
    reloaded, _ = config.load_config(tmp_path)
    assert reloaded["capture"]["retention_days"] == 7
    assert reloaded["capture"]["max_storage_mb"] == 512
  finally:
    srv.stop()


def test_touch_poller_is_single_threaded_no_background_thread() -> None:
  import threading
  from tools.sentry import sentry_ui

  poller = sentry_ui._TouchPoller()
  assert not hasattr(poller, "start") and not hasattr(poller, "_sleeping")
  assert not any(t.name == "sentry-touch" for t in threading.enumerate())


def test_camerad_lease_manager_refcounts_and_disables_ir_on_zero(tmp_path: Path) -> None:
  fake_bin = tmp_path / "camerad"
  fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
  mgr = capture.CameradLeaseManager(camerad_bin=fake_bin)

  fake_proc = MagicMock()
  fake_proc.poll.return_value = None
  with patch("subprocess.Popen", return_value=fake_proc) as mock_popen, \
       patch("tools.sentry.power.disable_ir_leds") as mock_ir:
    with mgr.lease() as ok1:
      assert ok1 is True
      assert mock_popen.call_count == 1
      with mgr.lease() as ok2:
        assert ok2 is True
        assert mock_popen.call_count == 1  # Shared single camerad instance.
      # Exiting inner lease must NOT kill camerad while outer lease holds it.
      fake_proc.terminate.assert_not_called()
      mock_ir.assert_not_called()
    # Exiting last lease terminates camerad and disables IR LEDs.
    fake_proc.terminate.assert_called_once()
    mock_ir.assert_called_once_with(mock=False)


def test_web_setup_security_content_length_cookie_ratelimit_and_idle_timeout(tmp_path: Path) -> None:
  import http.client
  import urllib.error
  import urllib.request
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
    idle_timeout_sec=1.5,
    max_auth_failures=3,
    auth_window_sec=60.0,
  )
  full_url, display_url = srv.start()
  try:
    assert srv.host_ip != "0.0.0.0"

    # Negative and malformed Content-Length -> 400; oversized -> 413.
    for hdr_val, expected_code in (("-1", 400), ("abc", 400), ("999999", 413)):
      conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
      conn.request("POST", "/save/email", body=b"", headers={"Content-Length": hdr_val})
      resp = conn.getresponse()
      resp.read()
      conn.close()
      assert resp.status == expected_code, f"Expected {expected_code} for Content-Length={hdr_val}, got {resp.status}"

    # Initial GET /?k= returns 303 with HttpOnly SameSite=Strict cookie and strips ?k=.
    conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
    conn.request("GET", f"/?k={srv.token}")
    r303 = conn.getresponse()
    r303.read()
    conn.close()
    assert r303.status == 303
    assert r303.getheader("Location") == "/"
    set_cookie = r303.getheader("Set-Cookie") or ""
    assert "sentry_session=" in set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie

    # Repeated bad tokens trigger 429 rate limiting.
    statuses = []
    for _ in range(4):
      try:
        urllib.request.urlopen(f"{display_url}/?k=bad", timeout=5)
      except urllib.error.HTTPError as exc:
        statuses.append(exc.code)
    assert 403 in statuses and 429 in statuses

    # Idle watchdog stops server automatically.
    deadline = time.monotonic() + 4.0
    while srv.is_running and time.monotonic() < deadline:
      time.sleep(0.1)
    assert srv.is_running is False
  finally:
    srv.stop()


def test_notifiers_enforce_https_and_discord_allowlist(tmp_path: Path) -> None:
  from tools.sentry import discord_notifier

  f = tmp_path / "snap.jpg"
  f.write_bytes(b"\xff\xd8JPG")

  assert discord_notifier.is_valid_discord_webhook_url("https://discord.com/api/webhooks/1/tok") is True
  assert discord_notifier.is_valid_discord_webhook_url("https://discordapp.com/api/webhooks/1/tok") is True
  assert discord_notifier.is_valid_discord_webhook_url("http://discord.com/api/webhooks/1/tok") is False
  assert discord_notifier.is_valid_discord_webhook_url("https://evil.example.com/api/webhooks/1/tok") is False
  assert discord_notifier.is_valid_discord_webhook_url("http://127.0.0.1:8080/api/webhooks/1/tok") is False

  res_d = discord_notifier.send_discord_alert(
    {"enabled": True, "webhook_url": "http://169.254.169.254/latest/meta-data"},
    {"front": f},
    reason="bump",
  )
  assert res_d["sent"] is False and res_d["error"] == "invalid_webhook_url"

  assert notifier.is_valid_ntfy_server_url("https://ntfy.sh") is True
  assert notifier.is_valid_ntfy_server_url("http://127.0.0.1:8080") is True
  assert notifier.is_valid_ntfy_server_url("http://ntfy.sh") is False
  res_n = notifier.send_ntfy_alert(
    {"enabled": True, "server_url": "http://ntfy.sh", "topic": "zp-test"},
    {"front": f},
    reason="bump",
  )
  assert res_n["sent"] is False and res_n["error"] == "invalid_server_url"


def test_daily_video_budget_persists_across_restarts(tmp_path: Path) -> None:
  from tools.sentry import video

  state_file = tmp_path / "video_budget.json"
  b1 = video.DailyVideoBudget(state_path=state_file)
  assert b1.record_upload() == 1
  assert b1.record_upload() == 2
  assert state_file.is_file()

  b2 = video.DailyVideoBudget(state_path=state_file)
  assert b2.count_today() == 2
  assert b2.can_upload(2) is False
  assert b2.can_upload(3) is True


def test_video_player_updates_reusable_texture_without_temp_files() -> None:
  import raylib_nb as rl_mod
  from tools.sentry import video

  player = video.VideoClipPlayer()
  fake_img = MagicMock()
  fake_tex = MagicMock(width=32, height=18)
  raw1 = bytes([10, 20, 30, 255]) * (32 * 18)
  raw2 = bytes([40, 50, 60, 255]) * (32 * 18)

  with patch("tempfile.mkstemp", side_effect=AssertionError("must not write temp PNGs")), \
       patch.object(rl_mod, "gen_image_color", return_value=fake_img) as mock_gen, \
       patch.object(rl_mod, "load_texture_from_image", return_value=fake_tex) as mock_load, \
       patch.object(rl_mod, "unload_image"), \
       patch.object(rl_mod, "set_texture_filter"), \
       patch.object(rl_mod, "update_texture") as mock_upd, \
       patch.object(rl_mod, "unload_texture"):
    t1 = player._upload_rgba_frame(raw1, 32, 18)
    t2 = player._upload_rgba_frame(raw2, 32, 18)
  assert t1 is fake_tex and t2 is fake_tex
  assert mock_gen.call_count == 1
  assert mock_load.call_count == 1
  assert mock_upd.call_count == 2  # Reused same texture in place.


def test_install_device_restores_governors_on_boot_loop_fallback() -> None:
  src = Path(__file__).with_name("install_device.sh").read_text(encoding="utf-8")
  assert "_SENTRY_PREV_GOV" in src
  assert "rfkill unblock bluetooth" in src
  assert "sudo -n sh -c" in src
  assert "msm-adreno-tz" in src
  assert "bw_hwmon" in src
  assert "memlat-cpu4" in src
  assert "force_bus_on" in src and "force_clk_on" in src and "force_rail_on" in src


def test_sentry_ui_screen_stack_and_controller_protocol(tmp_path: Path) -> None:
  from tools.sentry import power, sentry_main, sentry_ui

  cfg, cfg_path = config.load_config(tmp_path)
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  assert isinstance(ctrl, sentry_ui.SentryControllerProtocol)

  ui = sentry_ui.SentryUI(
    state=ctrl.state,
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    captures_dir=ctrl.output_dir,
    controller=ctrl,
  )
  assert ui.top_screen.name == "main"
  ui._open_settings_menu()
  assert ui.top_screen.name == "settings_menu" and ui.has_screen("settings_menu") is True
  ui._open_web_setup()
  assert ui.top_screen.name == "web_setup"
  ui._close_web_setup()
  assert ui.top_screen.name == "settings_menu"
  ui._close_settings_menu()
  assert ui.top_screen.name == "main" and ui.has_screen("settings_menu") is False

  ui._open_alerts_menu()
  assert ui.top_screen.name == "alerts_menu" and ui.has_screen("alerts_menu") is True
  ui._open_email_editor()
  assert ui.top_screen.name == "email_editor"
  ui._open_web_setup(replace_top=True)
  assert ui.top_screen.name == "web_setup" and ui.has_screen("email_editor") is False
  ui._close_web_setup()
  assert ui.top_screen.name == "alerts_menu"
  ui._close_alerts_menu()
  assert ui.top_screen.name == "main"


def test_smtp_ssl_enforces_verified_context(tmp_path: Path) -> None:
  import ssl
  from tools.sentry import email_notifier

  f1 = tmp_path / "20261226_120000_bump_front.jpg"
  f1.write_bytes(b"\xff\xd8JPG")
  email_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.example.com",
    "smtp_port": 465,
    "use_tls": True,
    "username": "u@example.com",
    "password": "pw",
    "from_addr": "u@example.com",
    "to_addrs": ["d@example.com"],
    "timeout_sec": 5,
  }
  fake_ssl = MagicMock()
  fake_ssl.__enter__.return_value = fake_ssl
  with patch("smtplib.SMTP_SSL", return_value=fake_ssl) as mock_cls:
    res = email_notifier.send_email_alert(email_cfg, {"front": f1}, reason="bump")
  assert res["sent"] is True
  ctx = mock_cls.call_args.kwargs.get("context")
  assert isinstance(ctx, ssl.SSLContext)
  assert ctx.verify_mode == ssl.CERT_REQUIRED
  assert ctx.check_hostname is True


def test_video_read_exact_and_immediate_resize() -> None:
  import numpy as np
  from tools.sentry import video

  class _ChunkedStream:
    def __init__(self, chunks: list[bytes]) -> None:
      self._chunks = list(chunks)

    def read(self, n: int) -> bytes:
      if not self._chunks:
        return b""
      c = self._chunks.pop(0)
      if len(c) > n:
        self._chunks.insert(0, c[n:])
        return c[:n]
      return c

  assert video._read_exact(_ChunkedStream([b"ab", b"cde", b"fgh"]), 6) == b"abcdef"
  assert video._read_exact(_ChunkedStream([b"ab"]), 6) == b"ab"

  assert video._fit_even_dimensions(640, 360, 160, 90) == (160, 90)


def test_camerad_lease_blocks_concurrent_start_during_teardown(tmp_path: Path) -> None:
  import threading
  fake_bin = tmp_path / "camerad"
  fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
  mgr = capture.CameradLeaseManager(camerad_bin=fake_bin)

  order: list[str] = []
  tearing_down = threading.Event()
  release_teardown = threading.Event()

  def _fake_terminate(_proc):
    order.append("terminate_start")
    tearing_down.set()
    release_teardown.wait(timeout=2.0)
    order.append("terminate_end")

  def _fake_ir(mock=False):
    del mock
    order.append("ir_off")

  fake_proc = MagicMock()
  fake_proc.poll.return_value = None

  def _holder() -> None:
    with mgr.lease():
      pass

  def _waiter() -> None:
    tearing_down.wait(timeout=2.0)
    with mgr.lease():
      order.append("second_acquired")

  with patch("subprocess.Popen", return_value=fake_proc), \
       patch.object(mgr, "_terminate_proc", side_effect=_fake_terminate), \
       patch("tools.sentry.power.disable_ir_leds", side_effect=_fake_ir):
    t1 = threading.Thread(target=_holder)
    t2 = threading.Thread(target=_waiter)
    t1.start()
    t2.start()
    assert tearing_down.wait(timeout=2.0)
    time.sleep(0.05)
    assert "second_acquired" not in order
    release_teardown.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

  assert order.index("ir_off") < order.index("second_acquired")


def test_web_setup_idle_callback_csrf_and_streaming_media(tmp_path: Path) -> None:
  import http.client
  import urllib.parse
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  out_dir = Path(cfg["capture"]["output_dir"])
  mp4 = out_dir / "20261226_120000_bump_front.mp4"
  mp4_data = b"\x00\x00\x00\x18ftypmp42" + b"Z" * 100000
  mp4.write_bytes(mp4_data)

  stopped = []
  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    on_stopped=lambda: stopped.append(True),
    mock=True,
    port=0,
    idle_timeout_sec=1.2,
  )
  srv.start()
  try:
    # Exchange token for cookie.
    conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
    conn.request("GET", f"/?k={srv.token}")
    r303 = conn.getresponse()
    r303.read()
    cookie = (r303.getheader("Set-Cookie") or "").split(";", 1)[0]
    conn.close()

    # Cookie-only POST without hidden CSRF token must be rejected (403).
    body_no_tok = urllib.parse.urlencode({"enabled": "1"}).encode("utf-8")
    conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
    conn.request("POST", "/save/ntfy", body=body_no_tok, headers={"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
    r_csrf = conn.getresponse()
    r_csrf.read()
    conn.close()
    assert r_csrf.status == 403

    # Cross-origin POST even with valid token must be rejected (403).
    body_tok = urllib.parse.urlencode({"token": srv.token, "enabled": "1"}).encode("utf-8")
    conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
    conn.request("POST", "/save/ntfy", body=body_tok, headers={"Origin": "http://evil.example", "Content-Type": "application/x-www-form-urlencoded"})
    r_orig = conn.getresponse()
    r_orig.read()
    conn.close()
    assert r_orig.status == 403

    # /media/ streams file intact across >64KB chunk boundary.
    conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
    conn.request("GET", f"/media/{mp4.name}", headers={"Cookie": cookie})
    r_vid = conn.getresponse()
    got = r_vid.read()
    conn.close()
    assert r_vid.status == 200 and got == mp4_data

    # Idle watchdog fires on_stopped callback.
    deadline = time.monotonic() + 4.0
    while not stopped and time.monotonic() < deadline:
      time.sleep(0.1)
    assert stopped == [True]
  finally:
    srv.stop()


def test_concurrent_config_updates_preserve_both_changes(tmp_path: Path) -> None:
  import threading
  _, cfg_path = config.load_config(tmp_path)

  def _set_ntfy() -> None:
    for i in range(15):
      config.save_ntfy_settings(cfg_path, topic=f"zp-topic-{i}", enabled=True)

  def _set_ret() -> None:
    for d in (3, 7, 14, 30) * 4:
      config.save_device_settings(cfg_path, retention_days=d)

  t1 = threading.Thread(target=_set_ntfy)
  t2 = threading.Thread(target=_set_ret)
  t1.start()
  t2.start()
  t1.join(timeout=5.0)
  t2.join(timeout=5.0)

  reloaded, _ = config.load_config(tmp_path)
  assert reloaded["ntfy"]["enabled"] is True
  assert reloaded["ntfy"]["topic"] == "zp-topic-14"
  assert reloaded["capture"]["retention_days"] == 30


def test_ntfy_dry_run_skips_read_bytes_and_missing_files_non_retryable(tmp_path: Path) -> None:
  from tools.sentry import discord_notifier, email_notifier

  f = tmp_path / "snap.jpg"
  f.write_bytes(b"\xff\xd8DATA")
  with patch.object(Path, "read_bytes", side_effect=AssertionError("dry-run must not read_bytes")):
    res = notifier.send_ntfy_alert({"enabled": False, "topic": ""}, {"front": f}, reason="bump", mock=True)
  assert res["dry_run"] is True and res["bytes"] == 6

  missing = tmp_path / "deleted.jpg"
  with patch.object(email_notifier, "_split_media", return_value=([("front", missing)], [])):
    res_e = email_notifier.send_email_alert(
      {
        "enabled": True,
        "provider": "smtp",
        "smtp_host": "smtp.example.com",
        "username": "u@example.com",
        "password": "pw",
        "to_addrs": ["d@example.com"],
      },
      {"front": missing},
      reason="bump",
    )
  assert res_e["sent"] is False and res_e["retryable"] is False

  with patch.object(discord_notifier, "_select_attachments", return_value=[missing]):
    res_d = discord_notifier.send_discord_alert(
      {"enabled": True, "webhook_url": "https://discord.com/api/webhooks/1/tok"},
      {"front": missing},
      reason="bump",
    )
  assert res_d["sent"] is False and res_d["retryable"] is False


def test_shutdown_device_uses_noninteractive_sudo_with_timeout() -> None:
  from tools.sentry import power

  with patch("subprocess.run") as mock_run:
    power.shutdown_device(mock=False)
    mock_run.assert_called_once_with(["sudo", "-n", "poweroff"], timeout=10, check=False)


def test_low_voltage_shutdown_runs_alerts_concurrently_under_deadline(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  called = []

  def _slow_alert(*_a, **_kw):
    called.append(time.monotonic())
    time.sleep(0.25)
    return {"sent": False, "dry_run": True}

  t0 = time.monotonic()
  with patch("tools.sentry.sentry_main.send_ntfy_alert", side_effect=_slow_alert), \
       patch("tools.sentry.sentry_main.send_discord_alert", side_effect=_slow_alert), \
       patch("tools.sentry.sentry_main.send_email_alert", side_effect=_slow_alert):
    ctrl._handle_low_voltage_shutdown(11.5, dict(cfg["voltage_guard"]))
  elapsed = time.monotonic() - t0
  assert len(called) == 3
  assert elapsed < 0.65  # Ran concurrently (~0.25s), not sequentially (~0.75s).
  assert ctrl.low_voltage_shutdown.is_set() is True


def test_web_setup_start_skips_reverse_dns_lookup(tmp_path: Path) -> None:
  import socket
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  state = {"cfg": cfg}
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
  )
  with patch.object(socket, "getfqdn", side_effect=AssertionError("must not run blocking reverse DNS")):
    t0 = time.monotonic()
    full_url, display_url = srv.start()
    elapsed = time.monotonic() - t0
  try:
    assert full_url.startswith("http://") and display_url.startswith("http://")
    assert elapsed < 1.0
  finally:
    srv.stop()


def test_round3_web_setup_validation_ppp_deprioritization_rebind_and_headers(tmp_path: Path) -> None:
  import http.client
  from tools.sentry import web_setup

  sample = "\n".join([
    "1: ppp0    inet 100.64.0.9/32 scope global ppp0",
    "2: rmnet_data0    inet 100.64.0.5/32 scope global rmnet_data0",
    "3: wlan0    inet 192.168.4.20/24 brd 192.168.4.255 scope global wlan0",
  ])
  with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=sample)):
    assert web_setup._detect_ip_from_ip_cmd() == "192.168.4.20"
    assert web_setup._detect_lan_only_ip() == "192.168.4.20"

  sample_ppp_only = "1: ppp0    inet 100.64.0.9/32 scope global ppp0\n"
  with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=sample_ppp_only)):
    assert web_setup._detect_lan_only_ip() is None

  cfg, cfg_path = config.load_config(tmp_path)
  state = {"cfg": cfg}
  srv = web_setup.SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: state["cfg"],
    on_cfg_updated=lambda c: state.__setitem__("cfg", c),
    on_test_channel=lambda _ch: {"sent": False, "dry_run": True},
    mock=True,
    port=0,
  )
  # Ingress URL & port validation reject bad inputs without touching config.
  _, err_d = srv._save_discord({"enabled": ["1"], "webhook_url": ["http://169.254.169.254/api/webhooks/1/x"]})
  assert err_d is True
  _, err_n = srv._save_ntfy({"enabled": ["1"], "server_url": ["http://ntfy.sh"]})
  assert err_n is True
  _, err_e = srv._save_email({"provider": ["smtp"], "smtp_port": ["99999"]})
  assert err_e is True
  _, err_e2 = srv._save_email({"provider": ["smtp"], "smtp_port": ["abc"]})
  assert err_e2 is True

  srv.start()
  try:
    conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
    conn.request("GET", "/?k=wrong")
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert resp.getheader("X-Content-Type-Options") == "nosniff"
  finally:
    srv.stop()


def test_round3_ffmpeg_uses_tempfile_stderr_not_pipe(tmp_path: Path) -> None:
  import subprocess
  import numpy as np
  from tools.sentry import video

  if video._find_ffmpeg() is None:
    return
  real_popen = subprocess.Popen
  seen_stderr = []

  def _spy_popen(*args, **kwargs):
    seen_stderr.append(kwargs.get("stderr"))
    return real_popen(*args, **kwargs)

  frames = [np.zeros((64, 64, 3), dtype=np.uint8) for _ in range(2)]
  with patch("subprocess.Popen", side_effect=_spy_popen):
    out = video.encode_rgb_frames_to_mp4(frames, tmp_path / "t.mp4", fps=4, width=64, height=64, crf=30)
  assert out is not None and out.is_file()
  assert seen_stderr and seen_stderr[0] != subprocess.PIPE


def test_round3_keyboard_drag_hysteresis_uses_current_key() -> None:
  from tools.sentry.mici_keyboard_ui import MiciInputState

  kb = MiciInputState()
  kb.open("", 0.0)
  k_a = next(k for row in kb.current_keys for k in row if k.char == "a")
  k_s = next(k for row in kb.current_keys for k in row if k.char == "s")
  kb.closest_key = k_s
  # Place pointer 2px past the midpoint toward 'a' (diff < KEY_DRAG_HYSTERESIS=5): must stick to 's'.
  mid_x = (k_a.orig_x + k_s.orig_x) / 2.0
  mid_y = (k_a.orig_y + k_s.orig_y) / 2.0
  assert kb._find_closest_key(mid_x - 1.5, mid_y) is k_s
  # Place pointer well past the midpoint toward 'a' (diff > 5): must switch to 'a'.
  assert kb._find_closest_key(mid_x - 10.0, mid_y) is k_a


def test_round3_camerad_force_shutdown_and_event_epoch_cache(tmp_path: Path) -> None:
  fake_bin = tmp_path / "camerad"
  fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
  mgr = capture.CameradLeaseManager(camerad_bin=fake_bin)
  fake_proc = MagicMock()
  fake_proc.poll.return_value = None
  with patch("subprocess.Popen", return_value=fake_proc), \
       patch("tools.sentry.power.disable_ir_leds") as mock_ir:
    with mgr.lease():
      mgr.force_shutdown()
      fake_proc.terminate.assert_called_once()
      mock_ir.assert_called_once_with(mock=False)

  f = tmp_path / "20261226_120000_bump_front.jpg"
  f.write_bytes(b"\xff\xd8JPG")
  events = capture.list_capture_events(tmp_path)
  assert len(events) == 1 and events[0].event_epoch is not None
  with patch("time.strptime", side_effect=AssertionError("must use cached event_epoch")):
    assert capture.event_timestamp_epoch(events[0]) == events[0].event_epoch


def test_round3_smtp_auth_non_retryable_reboot_flags_and_example_config(tmp_path: Path) -> None:
  import json
  import smtplib
  from tools.sentry import email_notifier, env

  f = tmp_path / "snap.jpg"
  f.write_bytes(b"\xff\xd8JPG")
  email_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "u@example.com",
    "password": "bad",
    "to_addrs": ["d@example.com"],
  }
  with patch("tools.sentry.email_notifier._send_via_smtp", side_effect=smtplib.SMTPAuthenticationError(535, b"bad")):
    r_auth = email_notifier.send_email_alert(email_cfg, {"front": f}, reason="bump")
  assert r_auth["sent"] is False and r_auth["retryable"] is False

  with patch("tools.sentry.email_notifier._send_via_smtp", side_effect=ValueError("newline in header")):
    r_val = email_notifier.send_email_alert(email_cfg, {"front": f}, reason="bump")
  assert r_val["sent"] is False and r_val["retryable"] is False

  with patch("subprocess.run") as mock_run, pytest.raises(SystemExit):
    env.trigger_transition(mock=False)
  mock_run.assert_called_once_with(["sudo", "-n", "reboot"], timeout=10, check=False)

  example_cfg = json.loads(Path(__file__).with_name("config.example.json").read_text(encoding="utf-8"))
  assert example_cfg["capture"]["retention_days"] == 14


def test_round4_video_lock_released_on_error_and_enqueue_nonblocking(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["video"]["enabled"] = True
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)

  # Even with _capture_thread stopped, enqueue_trigger must never block past maxsize=16.
  for i in range(25):
    ctrl.enqueue_trigger("bump", f"d{i}", is_heartbeat=False)
  assert ctrl._capture_queue.qsize() == 16

  # An exception between _video_lock.acquire() and _spawn_video_clip_locked() must release _video_lock.
  with patch.object(ctrl, "_cached_capture_count", side_effect=OSError("stat boom")):
    with pytest.raises(OSError):
      ctrl._execute_capture("bump", "d", is_heartbeat=False)
  assert ctrl._video_lock.acquire(blocking=False) is True
  ctrl._video_lock.release()


def test_round4_web_setup_test_routes_abort_on_validation_error_and_media_no_double_header(tmp_path: Path) -> None:
  import http.client
  import urllib.parse
  from tools.sentry.web_setup import SetupWebServer

  cfg, cfg_path = config.load_config(tmp_path)
  media = Path(cfg["capture"]["output_dir"]) / "20261226_120000_bump_front.jpg"
  media.write_bytes(b"\xff\xd8" + b"X" * 64)
  tested: list[str] = []
  srv = SetupWebServer(
    cfg_path=cfg_path,
    get_cfg=lambda: cfg,
    on_cfg_updated=lambda new_cfg: cfg.update(new_cfg),
    on_test_channel=lambda ch: (tested.append(ch) or {"sent": True, "dry_run": False}),
    mock=True,
    port=0,
  )
  _full, _disp = srv.start()
  try:
    for route, extra in (
      ("/test/discord", {"webhook_url": "http://169.254.169.254/latest/meta-data"}),
      ("/test/ntfy", {"server_url": "http://evil.example.com"}),
      ("/test/email", {"provider": "smtp", "smtp_port": "99999"}),
    ):
      body = urllib.parse.urlencode({"token": srv.token, **extra})
      conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
      conn.request(
        "POST",
        route,
        body=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Host": f"{srv.host_ip}:{srv.port}"},
      )
      resp = conn.getresponse()
      resp.read()
      conn.close()
      assert resp.status == 303
      loc = resp.getheader("Location") or ""
      assert "err=1" in loc, f"{route} did not report validation error: {loc}"
    assert tested == [], f"/test/* routes ran despite validation errors: {tested}"

    # Simulate OSError mid-stream after headers are flushed; must not emit raw 404 HTML into body.
    def _boom_copy(_src, dst, length=65536):
      del length
      dst.write(b"PART")
      raise OSError("mid-stream disk error")

    with patch("tools.sentry.web_setup.shutil.copyfileobj", side_effect=_boom_copy):
      conn = http.client.HTTPConnection(srv.host_ip, srv.port, timeout=5)
      conn.request("GET", f"/media/{media.name}?k={srv.token}")
      resp = conn.getresponse()
      try:
        raw = resp.read()
      except http.client.IncompleteRead as exc:
        raw = exc.partial
      conn.close()
    assert resp.status == 200
    assert raw.startswith(b"PART")
    assert b"404 Not Found" not in raw
  finally:
    srv.stop()


def test_round4_install_device_restores_hw_on_both_exit_paths() -> None:
  src = Path(__file__).with_name("install_device.sh").read_text(encoding="utf-8")
  assert "_sentry_restore_hw()" in src
  assert src.count("\n      _sentry_restore_hw\n") == 2


def test_round4_pop_screen_only_resumes_when_top_popped() -> None:
  from tools.sentry import power, sentry_ui, ui_screens

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
  )
  resumed: list[str] = []

  class _SpyScreen(ui_screens.Screen):
    def __init__(self, name: str):
      self.name = name

    def on_resume(self, _ui) -> None:
      resumed.append(self.name)

  s_mid = _SpyScreen("mid")
  s_top = _SpyScreen("top")
  ui.push_screen(s_mid)
  ui.push_screen(s_top)
  resumed.clear()

  # Popping buried screen must NOT invoke on_resume() on top.
  ui.pop_screen("mid")
  assert resumed == []
  assert ui.top_screen is s_top

  # Popping top screen DOES invoke on_resume() on the newly exposed screen.
  ui.pop_screen("top")
  assert ui.top_screen.name == "main"


def test_round4_voltage_guard_thread_safe() -> None:
  import threading
  from tools.sentry.voltage_guard import VoltageGuard

  vg = VoltageGuard({"enabled": True, "min_voltage_v": 12.8, "startup_grace_sec": 0.0, "sustain_sec": 60.0}, start_time=0.0)
  assert hasattr(vg, "_lock")
  errors: list[Exception] = []

  def _writer() -> None:
    try:
      for i in range(50):
        vg.update_config({"enabled": True, "min_voltage_v": 12.0 + (i % 2), "startup_grace_sec": 0.0, "sustain_sec": 60.0})
    except Exception as exc:
      errors.append(exc)

  def _reader() -> None:
    try:
      for i in range(50):
        vg.update(12.4, now=float(i))
    except Exception as exc:
      errors.append(exc)

  t1 = threading.Thread(target=_writer)
  t2 = threading.Thread(target=_reader)
  t1.start()
  t2.start()
  t1.join(timeout=5)
  t2.join(timeout=5)
  assert errors == []


def test_round4_video_read_exact_timeout_and_subprocess_errors() -> None:
  import os
  import subprocess
  import time as _t
  from tools.sentry import env, power, video

  r_fd, w_fd = os.pipe()
  try:
    with os.fdopen(r_fd, "rb", buffering=0) as r_stream:
      t0 = _t.monotonic()
      with pytest.raises(TimeoutError):
        video._read_exact(r_stream, 16, timeout_sec=0.05)
      assert (_t.monotonic() - t0) < 1.0
  finally:
    os.close(w_fd)

  with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["sudo", "-n", "poweroff"], 10)):
    power.shutdown_device(mock=False)

  with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["sudo", "-n", "reboot"], 10)), pytest.raises(SystemExit):
    env.trigger_transition(mock=False)


def test_round5_sentry_ui_stop_event_and_should_stop() -> None:
  import threading
  from tools.sentry import power, sentry_ui

  stop_ev = threading.Event()
  shut_ev = threading.Event()
  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    shutdown_event=shut_ev,
    stop_event=stop_ev,
  )
  assert ui._should_stop() is False
  stop_ev.set()
  assert ui._should_stop() is True


def test_round5_prune_captures_scans_once(tmp_path: Path) -> None:
  import time as _t

  now = _t.mktime((2026, 12, 26, 15, 0, 0, 0, 0, -1))
  old = _write_dual_event(tmp_path, "20261201_100000", "bump")
  mid = _write_dual_event(tmp_path, "20261224_100000", "tilt")
  new = _write_dual_event(tmp_path, "20261226_100000", "bump")
  real_list = capture.list_capture_events
  with patch("tools.sentry.capture.list_capture_events", wraps=real_list) as spy:
    removed = capture.prune_captures(tmp_path, max_storage_mb=0.0, retention_days=7, now=now)
  assert spy.call_count == 1
  assert removed == 8
  assert all(not p.exists() for p in old + mid)
  assert all(p.is_file() for p in new)


def test_round5_imu_monitor_start_new_session_and_safe_stop() -> None:
  import subprocess
  from tools.sentry import imu

  mon = imu.ImuMonitor({}, cooldown_sec=60.0, mock=False)
  fake_proc = MagicMock(pid=99999)
  fake_proc.poll.return_value = None
  fake_proc.wait.side_effect = subprocess.TimeoutExpired(["sensord"], 5)
  with patch("tools.sentry.imu._IioAccelReader.probe", return_value=None), \
       patch("subprocess.Popen", return_value=fake_proc) as mock_popen, \
       patch.dict("sys.modules", {"openpilot.cereal.messaging": MagicMock()}):
    mon.start()
  assert mock_popen.call_args.kwargs.get("start_new_session") is True

  with patch("os.getpgid", side_effect=OSError("no process")), \
       patch("os.killpg", side_effect=OSError("no group")):
    mon.stop()
  assert mon._started is False


def test_round5_discord_video_retryable_queued(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["video"]["enabled"] = True
  cfg["video"]["upload_on_high_priority"] = True
  cfg["discord"]["enabled"] = True
  cfg["discord"]["webhook_url"] = "https://discord.com/api/webhooks/1/tok"
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  jpg = Path(cfg["capture"]["output_dir"]) / "20261226_120000_bump_front.jpg"
  mp4 = Path(cfg["capture"]["output_dir"]) / "20261226_120000_bump_front.mp4"
  jpg.write_bytes(b"\xff\xd8JPG")
  mp4.write_bytes(b"\x00" * 64)

  assert ctrl._video_lock.acquire(blocking=False) is True
  with patch("tools.sentry.sentry_main.record_event_clips", return_value={"front": mp4}), \
       patch("tools.sentry.sentry_main.send_email_alert", return_value={"sent": False, "dry_run": True, "skipped": True}), \
       patch("tools.sentry.sentry_main.send_ntfy_alert", return_value={"sent": False, "dry_run": True}), \
       patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": False, "dry_run": False, "retryable": True, "status_code": 429}):
    ctrl._spawn_video_clip_locked("bump", "d", {"front": jpg}, send_combined_email=False)
    with ctrl._video_thread_lock:
      vt = ctrl._video_thread
    assert vt is not None
    vt.join(timeout=5)
  assert len(ctrl._pending_discord) == 1
  assert ctrl._pending_discord[0]["reason"] == "bump-video"


def test_round6_web_setup_start_failure_rolls_back_and_deepcopy_snapshot(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  cfg["power_and_ui"]["disable_wifi"] = True
  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=False)

  # Deep-copied snapshot must isolate nested dicts from controller config.
  snap = ctrl._get_cfg_snapshot()
  orig_host = ctrl.cfg["email"]["smtp_host"]
  snap["email"]["smtp_host"] = "mutated.example.com"
  assert ctrl.cfg["email"]["smtp_host"] == orig_host

  # If SetupWebServer.start() raises OSError, start_web_setup() must roll back _web_setup and Wi-Fi.
  fake_srv = MagicMock()
  fake_srv.start.side_effect = OSError("address in use")
  with patch("tools.sentry.sentry_main.SetupWebServer", return_value=fake_srv), \
       patch("tools.sentry.sentry_main.set_wifi_enabled") as mock_wifi:
    full_url, display_url = ctrl.start_web_setup()
  assert (full_url, display_url) == ("", "")
  assert ctrl._web_setup is None
  assert [c.args for c in mock_wifi.call_args_list] == [(True,), (False,)]
  assert [c.kwargs for c in mock_wifi.call_args_list] == [{"mock": False}, {"mock": False}]


def test_gallery_ignores_stray_release_from_main_screen_tap(tmp_path: Path) -> None:
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui, ui_screens

  jpg = tmp_path / "20261226_120000_bump_front.jpg"
  mp4 = tmp_path / "20261226_120000_bump_front.mp4"
  jpg.write_bytes(b"\xff\xd8" + b"0" * 32)
  mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(initial_captures=1),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    captures_dir=tmp_path,
  )
  captures_rect, _, _, _ = ui_screens.MainScreen.compute_rects(ui)
  cx = captures_rect.x + captures_rect.width / 2.0
  cy = captures_rect.y + captures_rect.height / 2.0

  # Simulate press on MainScreen captures button -> opens GalleryScreen.
  press_main = ui_screens.FrameInput(
    mouse_pos=rl_mod.Vector2(cx, cy), lx=cx, ly=cy, clicked=True, mouse_down=True, released=False, dt=0.016, now=1.0
  )
  with patch("tools.sentry.ui_screens.VideoClipPlayer.open", return_value=True) as mock_open:
    ui.top_screen.handle_input(ui, press_main)
    assert ui.top_screen.name == "gallery"

    # Next frame: release of that same tap inside GalleryScreen vp_rect must NOT start playback.
    stray_release = ui_screens.FrameInput(
      mouse_pos=rl_mod.Vector2(cx, cy), lx=cx, ly=cy, clicked=False, mouse_down=False, released=True, dt=0.016, now=1.05
    )
    ui.top_screen.handle_input(ui, stray_release)
    assert ui._gallery_screen.video_player is None
    assert mock_open.call_count == 0

    # Cancelled short swipe-down from top header releasing inside vp_rect must NOT start playback.
    header_press = ui_screens.FrameInput(
      mouse_pos=rl_mod.Vector2(268.0, 12.0), lx=268.0, ly=12.0, clicked=True, mouse_down=True, released=False, dt=0.016, now=1.5
    )
    header_release = ui_screens.FrameInput(
      mouse_pos=rl_mod.Vector2(268.0, 62.0), lx=268.0, ly=62.0, clicked=False, mouse_down=False, released=True, dt=0.016, now=1.55
    )
    ui.top_screen.handle_input(ui, header_press)
    ui.top_screen.handle_input(ui, header_release)
    assert ui._gallery_screen.video_player is None
    assert mock_open.call_count == 0

    # A genuine tap inside GalleryScreen vp_rect (even fast single-frame press+release) MUST start playback.
    real_tap = ui_screens.FrameInput(
      mouse_pos=rl_mod.Vector2(268.0, 140.0), lx=268.0, ly=140.0, clicked=True, mouse_down=False, released=True, dt=0.016, now=2.0
    )
    ui.top_screen.handle_input(ui, real_tap)
    assert ui._gallery_screen.video_player is not None
    assert mock_open.call_count == 1
    ui._gallery_screen.stop_video()


def test_video_encode_preserves_source_aspect_ratio(tmp_path: Path) -> None:
  import numpy as np
  from tools.sentry import video

  # 4:3 frame fit into 640x360 box must become 480x360 (4:3), not stretched to 640x360 (16:9).
  assert video._fit_even_dimensions(960, 720, 640, 360) == (480, 360)

  mp4 = tmp_path / "aspect_4x3.mp4"
  frames = [np.full((720, 960, 3), i * 20, dtype=np.uint8) for i in range(4)]
  out = video.encode_rgb_frames_to_mp4(frames, mp4, fps=4, width=640, height=360, crf=30)
  assert out == mp4 and mp4.is_file()
  probed_w, probed_h, _fps = video._probe_video_meta(mp4)
  assert (probed_w, probed_h) == (480, 360)


def test_gallery_auto_refreshes_when_mp4_finishes_recording(tmp_path: Path) -> None:
  import os
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui, ui_screens

  jpg = tmp_path / "20261226_120000_cabin-motion_driver.jpg"
  mp4 = tmp_path / "20261226_120000_cabin-motion_driver.mp4"
  jpg.write_bytes(b"\xff\xd8" + b"0" * 32)

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(initial_captures=1),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
    captures_dir=tmp_path,
  )
  ui._open_gallery()
  _, _, _, cur_vid = ui._gallery_screen.current_event_and_media()
  assert cur_vid is None

  # Simulate sentry-video finishing and atomically writing the paired MP4 after gallery opened.
  prev_ns = tmp_path.stat().st_mtime_ns
  mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
  if tmp_path.stat().st_mtime_ns == prev_ns:
    os.utime(tmp_path, ns=(prev_ns + 1_000_000_000, prev_ns + 1_000_000_000))

  tap = ui_screens.FrameInput(
    mouse_pos=rl_mod.Vector2(268.0, 140.0), lx=268.0, ly=140.0, clicked=True, mouse_down=False, released=True, dt=0.016, now=1.0
  )
  with patch("tools.sentry.ui_screens.VideoClipPlayer.open", return_value=True) as mock_open:
    ui._gallery_screen.handle_input(ui, tap)
  assert mock_open.call_count == 1
  assert mock_open.call_args.args[0] == mp4
  ui._gallery_screen.stop_video()


def test_touch_poller_agnos_disables_mouse_position_fallback() -> None:
  import raylib_nb as rl_mod
  from tools.sentry import sentry_ui

  poller = sentry_ui._TouchPoller(poll_explicit=True, allow_mouse_fallback=False)
  poll_calls = 0

  def _fake_poll() -> None:
    nonlocal poll_calls
    poll_calls += 1

  with (
    patch.object(rl_mod, "poll_input_events", side_effect=_fake_poll),
    patch.object(rl_mod, "get_mouse_position", return_value=rl_mod.Vector2(99.0, 99.0)) as mock_mouse_pos,
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(420.0, 180.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=True),
    patch.object(rl_mod, "is_mouse_button_released", return_value=False),
    patch.object(rl_mod, "is_mouse_button_down", return_value=True),
  ):
    poller.poll_once()

  pos1, clicked1, down1, released1 = poller.consume()
  assert poll_calls == 1
  assert (float(pos1.x), float(pos1.y)) == (420.0, 180.0)
  assert clicked1 is True and down1 is True and released1 is False
  mock_mouse_pos.assert_not_called()

  # On evdev release, touch_position resets to (0, 0): must NOT fall back to get_mouse_position().
  with (
    patch.object(rl_mod, "poll_input_events", side_effect=_fake_poll),
    patch.object(rl_mod, "get_mouse_position", return_value=rl_mod.Vector2(99.0, 99.0)) as mock_mouse_pos,
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=False),
    patch.object(rl_mod, "is_mouse_button_released", return_value=True),
    patch.object(rl_mod, "is_mouse_button_down", return_value=False),
  ):
    poller.poll_once()

  pos2, clicked2, down2, released2 = poller.consume()
  assert poll_calls == 2
  assert (float(pos2.x), float(pos2.y)) == (420.0, 180.0)
  assert clicked2 is False and down2 is False and released2 is True
  mock_mouse_pos.assert_not_called()


def test_sentry_ui_agnos_polls_input_while_mouse_down_and_needs_60fps() -> None:
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui

  # Simulate _raylib_comma: end_drawing() does NOT call poll_input_events().
  # Only explicit poll_input_events() advances the touch state.
  script = [
    ((0.0, 0.0), False, False, False),       # Frame 1: idle
    ((480.0, 186.0), True, True, False),     # Frame 2: press Disable button -> pushes DisableConfirmScreen
    ((480.0, 186.0), False, True, False),    # Frame 3: held while mouse_down=True & needs_60fps=True
    ((0.0, 0.0), False, False, True),        # Frame 4: release while still on DisableConfirmScreen (needs_60fps=True)
    ((0.0, 0.0), False, False, False),       # Frame 5: idle after release
  ]
  idx = -1
  poll_calls = 0
  saw_needs_60fps = False
  saw_held_poll = False
  frames = 0

  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=False,
  )

  def _cur() -> tuple[tuple[float, float], bool, bool, bool]:
    if idx < 0:
      return ((0.0, 0.0), False, False, False)
    return script[min(idx, len(script) - 1)]

  def _fake_poll() -> None:
    nonlocal idx, poll_calls, saw_held_poll
    poll_calls += 1
    idx += 1
    if idx == 2:
      saw_held_poll = True

  def _fake_end_drawing() -> None:
    nonlocal frames, saw_needs_60fps
    frames += 1
    if ui.has_screen("disable_confirm") and ui.top_screen.needs_60fps(ui):
      saw_needs_60fps = True
    if idx >= len(script) - 1 or frames >= 10:
      ui._exit_requested = True

  with (
    patch.object(rl_mod, "init_window"),
    patch.object(rl_mod, "close_window"),
    patch.object(rl_mod, "set_target_fps"),
    patch.object(rl_mod, "window_should_close", return_value=False),
    patch.object(rl_mod, "begin_drawing"),
    patch.object(rl_mod, "end_drawing", side_effect=_fake_end_drawing),
    patch.object(rl_mod, "get_frame_time", return_value=0.016),
    patch.object(rl_mod, "is_key_pressed", return_value=False),
    patch.object(rl_mod, "poll_input_events", side_effect=_fake_poll),
    patch.object(rl_mod, "get_touch_position", side_effect=lambda _slot: rl_mod.Vector2(*_cur()[0])),
    patch.object(rl_mod, "get_mouse_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", side_effect=lambda _btn: _cur()[1]),
    patch.object(rl_mod, "is_mouse_button_down", side_effect=lambda _btn: _cur()[2]),
    patch.object(rl_mod, "is_mouse_button_released", side_effect=lambda _btn: _cur()[3]),
    patch.object(sentry_ui, "_load_fonts", return_value=(None, None, None, None, [])),
    patch.object(sentry_ui, "_load_mici_slider_textures", return_value={}),
    patch.object(sentry_ui, "_load_mici_ui_textures", return_value={}),
    patch.object(sentry_ui, "load_keyboard_textures", return_value={}),
    patch.object(sentry_ui, "unload_keyboard_textures"),
    patch.object(ui, "_render_stack"),
  ):
    ui.run()

  assert ui.has_screen("disable_confirm")
  assert saw_needs_60fps is True
  assert saw_held_poll is True
  assert poll_calls >= len(script)


def test_sentry_ui_mock_does_not_double_poll_input_events() -> None:
  import raylib_nb as rl_mod
  from tools.sentry import power, sentry_ui

  frames = 0
  ui = sentry_ui.SentryUI(
    state=sentry_ui.SentryState(),
    backlight=power.BacklightController(mock=True),
    screen_timeout_sec=15.0,
    mock=True,
  )

  def _fake_end_drawing() -> None:
    nonlocal frames
    frames += 1
    if frames >= 3:
      ui._exit_requested = True

  with (
    patch.object(rl_mod, "init_window"),
    patch.object(rl_mod, "close_window"),
    patch.object(rl_mod, "set_target_fps"),
    patch.object(rl_mod, "window_should_close", return_value=False),
    patch.object(rl_mod, "begin_drawing"),
    patch.object(rl_mod, "end_drawing", side_effect=_fake_end_drawing),
    patch.object(rl_mod, "get_frame_time", return_value=0.016),
    patch.object(rl_mod, "is_key_pressed", return_value=False),
    patch.object(rl_mod, "poll_input_events") as mock_poll,
    patch.object(rl_mod, "get_touch_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "get_mouse_position", return_value=rl_mod.Vector2(0.0, 0.0)),
    patch.object(rl_mod, "is_mouse_button_pressed", return_value=False),
    patch.object(rl_mod, "is_mouse_button_down", return_value=False),
    patch.object(rl_mod, "is_mouse_button_released", return_value=False),
    patch.object(sentry_ui, "_load_fonts", return_value=(None, None, None, None, [])),
    patch.object(sentry_ui, "_load_mici_slider_textures", return_value={}),
    patch.object(sentry_ui, "_load_mici_ui_textures", return_value={}),
    patch.object(sentry_ui, "load_keyboard_textures", return_value={}),
    patch.object(sentry_ui, "unload_keyboard_textures"),
    patch.object(ui, "_render_stack"),
  ):
    ui.run()

  assert frames == 3
  mock_poll.assert_not_called()


def test_remote_view_coordinate_mapping_and_evdev_packets() -> None:
  import os
  import struct
  from tools.sentry import remote_view

  # Exact inverse transforms for 240x536 portrait panel at all 4 rotations.
  assert remote_view.map_display_to_evdev(0.0, 0.0, 270, 240, 536) == (0, 536)
  assert remote_view.map_display_to_evdev(1.0, 0.0, 270, 240, 536) == (0, 0)
  assert remote_view.map_display_to_evdev(0.0, 1.0, 270, 240, 536) == (240, 536)
  assert remote_view.map_display_to_evdev(1.0, 1.0, 270, 240, 536) == (240, 0)

  assert remote_view.map_display_to_evdev(0.0, 0.0, 90, 240, 536) == (240, 0)
  assert remote_view.map_display_to_evdev(1.0, 1.0, 90, 240, 536) == (0, 536)
  assert remote_view.map_display_to_evdev(0.25, 0.5, 0, 240, 536) == (60, 268)
  assert remote_view.map_display_to_evdev(0.25, 0.5, 180, 240, 536) == (180, 268)
  # Clamps out-of-range coordinates.
  assert remote_view.map_display_to_evdev(-0.5, 1.5, 0, 240, 536) == (0, 536)

  r_fd, w_fd = os.pipe()
  try:
    inj = remote_view.EvdevTouchInjector(mock=False, fd=w_fd)
    ex1, ey1 = inj.down(0.5, 0.25, rot_deg=270)
    assert (ex1, ey1) == (60, 268)
    ex2, ey2 = inj.move(0.75, 0.25, rot_deg=270)
    assert (ex2, ey2) == (60, 134)
    inj.up()
    raw = os.read(r_fd, 4096)
  finally:
    os.close(r_fd)
    os.close(w_fd)

  # down (6) + move (4) + up (4) = 14 events x 24 bytes each.
  assert len(raw) == 14 * 24
  events = [struct.unpack_from("<qqHHi", raw, i * 24)[2:] for i in range(14)]
  assert events[:6] == [
    (0x03, 0x2F, 0),
    (0x03, 0x39, 1),
    (0x03, 0x35, 60),
    (0x03, 0x36, 268),
    (0x01, 0x14A, 1),
    (0x00, 0x00, 0),
  ]
  assert events[6:10] == [
    (0x03, 0x2F, 0),
    (0x03, 0x35, 60),
    (0x03, 0x36, 134),
    (0x00, 0x00, 0),
  ]
  assert events[10:14] == [
    (0x03, 0x2F, 0),
    (0x03, 0x39, -1),
    (0x01, 0x14A, 0),
    (0x00, 0x00, 0),
  ]


def test_remote_view_server_endpoints_and_range_streaming(tmp_path: Path) -> None:
  import http.client
  import json
  from tools.sentry import remote_view

  caps = tmp_path / "captures"
  caps.mkdir()
  jpg = caps / "20261226_120000_cabin-motion_driver.jpg"
  mp4 = caps / "20261226_120000_cabin-motion_driver.mp4"
  jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"J" * 32)
  mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"0123456789ABCDEF" * 4
  mp4.write_bytes(mp4_bytes)
  secret = tmp_path / "secret.mp4"
  secret.write_bytes(b"nope")

  realdata = tmp_path / "realdata"
  realdata.mkdir()

  srv = remote_view.RemoteViewServer(
    host="127.0.0.1",
    port=0,
    captures_dir=caps,
    realdata_dir=realdata,
    rot_deg=270,
    mock=True,
  )
  srv.start()
  try:
    def req(method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes, dict[str, str]]:
      conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
      try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        return r.status, data, hdrs
      finally:
        conn.close()

    code, html_body, hdrs = req("GET", "/")
    assert code == 200 and b"Comma 4 Remote View" in html_body
    assert hdrs.get("x-frame-options") == "DENY"
    assert hdrs.get("x-content-type-options") == "nosniff"

    code, st_body, _ = req("GET", "/api/status")
    st = json.loads(st_body.decode("utf-8"))
    assert code == 200 and st["rot_deg"] == 270 and st["mock"] is True and "backlight" in st
    assert "captures_count" not in st and "drive_count" not in st

    code, snap_body, snap_hdrs = req("GET", "/snapshot.jpg")
    assert code == 200 and snap_hdrs.get("content-type") == "image/jpeg" and snap_body.startswith(b"\xff\xd8")

    # CSRF protection: wrong Content-Type, mismatched Origin, or disallowed Host rejected with 403.
    code, _, _ = req(
      "POST", "/api/touch",
      body=json.dumps({"action": "down", "nx": 0.5, "ny": 0.25}).encode("utf-8"),
      headers={"Content-Type": "text/plain"},
    )
    assert code == 403
    code, _, _ = req(
      "POST", "/api/touch",
      body=json.dumps({"action": "down", "nx": 0.5, "ny": 0.25}).encode("utf-8"),
      headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
    )
    assert code == 403
    code, _, _ = req(
      "POST", "/api/touch",
      body=json.dumps({"action": "down", "nx": 0.5, "ny": 0.25}).encode("utf-8"),
      headers={"Content-Type": "application/json", "Host": "evil.example"},
    )
    assert code == 403

    code, rot_body, _ = req("POST", "/api/rotate", body=b"{}", headers={"Content-Type": "application/json"})
    assert code == 200 and json.loads(rot_body.decode("utf-8"))["rot_deg"] == 90

    code, t_body, _ = req(
      "POST", "/api/touch",
      body=json.dumps({"action": "down", "nx": 0.5, "ny": 0.25}).encode("utf-8"),
      headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{srv.port}"},
    )
    assert code == 200 and json.loads(t_body.decode("utf-8"))["ok"] is True

    code, cap_body, _ = req("GET", "/api/captures")
    ev_list = json.loads(cap_body.decode("utf-8"))["events"]
    assert code == 200 and len(ev_list) == 1 and ev_list[0]["cameras"][0]["video_url"].endswith(".mp4")

    # Byte-range request returns 206 Partial Content with exact slice.
    code, rng_body, rng_hdrs = req("GET", f"/media/{mp4.name}", headers={"Range": "bytes=0-15"})
    assert code == 206 and rng_body == mp4_bytes[:16]
    assert rng_hdrs.get("content-range") == f"bytes 0-15/{len(mp4_bytes)}"

    # Path traversal blocked.
    code, _, _ = req("GET", "/media/..%2Fsecret.mp4")
    assert code in (400, 404)

    # Invalid / oversized Content-Length rejected.
    code, _, _ = req("POST", "/api/touch", body=b"", headers={"Content-Type": "application/json", "Content-Length": "-5"})
    assert code == 400
    code, _, _ = req("POST", "/api/touch", body=b"", headers={"Content-Type": "application/json", "Content-Length": "999999"})
    assert code == 413
  finally:
    srv.stop()


def _extract_annex_b_frames_from_ts(ts_bytes: bytes) -> list[bytes]:
  """Parse 188-byte MPEG-TS packets and split PES payloads into Annex-B H.264 access units."""
  units: list[bytes] = []
  cur: bytearray | None = None
  for off in range(0, len(ts_bytes) - 187, 188):
    pkt = ts_bytes[off : off + 188]
    if pkt[0] != 0x47:
      continue
    pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
    if pid in (0x0000, 0x0011, 0x1000):
      continue
    pusi = bool(pkt[1] & 0x40)
    afc = (pkt[3] >> 4) & 0x03
    pos = 4
    if afc in (2, 3):
      pos += 1 + pkt[4]
    if afc in (0, 2) or pos >= 188:
      continue
    payload = pkt[pos:]
    if pusi and payload[:4] == b"\x00\x00\x01\xe0":
      hdr_len = payload[8]
      es_start = 9 + hdr_len
      if es_start > len(payload):
        continue
      if cur:
        units.append(bytes(cur))
      cur = bytearray(payload[es_start:])
    elif cur is not None:
      cur.extend(payload)
  if cur:
    units.append(bytes(cur))
  return units


def test_video_yuv420p_extract_and_h264_remux(tmp_path: Path) -> None:
  import shutil
  import subprocess
  from types import SimpleNamespace
  import numpy as np
  from tools.sentry import video

  w, h = 1344, 760
  y = np.full((h, w), 100, dtype=np.uint8)
  y[:, : w // 2] = 180
  uv = np.full((h // 2, w), 128, dtype=np.uint8)
  raw_nv12 = y.tobytes() + uv.tobytes()
  buf = SimpleNamespace(width=w, height=h, stride=w, uv_offset=w * h, data=raw_nv12)

  fw, fh, payload = video._extract_yuv420p_frame(buf, max_w=640, max_h=360)
  assert (fw, fh) == (672, 380)
  assert len(payload) == fw * fh * 3 // 2

  ffmpeg = video._find_ffmpeg()
  assert ffmpeg is not None
  src_ts = tmp_path / "fixture.ts"
  subprocess.run(
    [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{fw}x{fh}", "-r", "20", "-i", "pipe:0", "-c:v", "libx264", "-preset", "ultrafast", "-g", "12", "-f", "mpegts", str(src_ts)],
    input=payload * 12,
    check=True,
    timeout=15,
  )
  access_units = _extract_annex_b_frames_from_ts(src_ts.read_bytes())
  assert len(access_units) == 12

  packed_ts = tmp_path / "packed.ts"
  with packed_ts.open("wb") as fh_out:
    ts_writer = video._MpegTsH264Writer(fh_out, fps=20)
    for idx, au in enumerate(access_units):
      ts_writer.write_frame(au, is_keyframe=(idx == 0))

  mp4 = tmp_path / "sample.mp4"
  out = video._remux_ts_to_mp4(packed_ts, mp4)
  assert out == mp4 and mp4.is_file()
  pw, ph, pfps = video._probe_video_meta(mp4)
  assert (pw, ph) == (672, 380)
  assert abs(pfps - 20.0) < 0.5

  ffprobe = shutil.which("ffprobe")
  if ffprobe:
    r = subprocess.run(
      [ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(mp4)],
      capture_output=True, text=True, check=True, timeout=15,
    )
    assert int(r.stdout.strip()) == 12


def test_video_encoderd_hardware_collection_and_remux(tmp_path: Path) -> None:
  import shutil
  import subprocess
  import sys
  from types import SimpleNamespace
  import numpy as np
  from tools.sentry import video

  ffmpeg = video._find_ffmpeg()
  assert ffmpeg is not None
  frame = np.full((180, 320, 3), 120, dtype=np.uint8)
  src_ts = tmp_path / "fixture.ts"
  subprocess.run(
    [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "320x180", "-r", "20", "-i", "pipe:0", "-c:v", "libx264", "-preset", "ultrafast", "-g", "40", "-f", "mpegts", str(src_ts)],
    input=frame.tobytes() * 40,
    check=True,
    timeout=15,
  )
  access_units = _extract_annex_b_frames_from_ts(src_ts.read_bytes())
  src_ts.unlink()
  assert len(access_units) == 40

  fake_enc = tmp_path / "encoderd"
  fake_enc.write_text("#!/bin/sh\n", encoding="utf-8")
  fake_proc = MagicMock(pid=9999)
  fake_proc.poll.return_value = None

  def _mk_msg(sock_name: str, header: bytes, data: bytes, flags: int):
    edat = SimpleNamespace(header=header, data=data, idx=SimpleNamespace(flags=flags))
    return SimpleNamespace(which=lambda: sock_name, **{sock_name: edat})

  # Feed one pre-keyframe packet WITH non-empty header (must be skipped),
  # then keyframe + 39 delta frames that ALSO carry a non-empty header (like v4l_encoder.cc).
  dup_hdr = b"\x00\x00\x00\x01\x67DUP"
  stream_queues = {
    "livestreamNarrowRoadEncodeData": [
      _mk_msg("livestreamNarrowRoadEncodeData", b"\x00\x00\x00\x01\x67FAKE", b"skip", 0),
      _mk_msg("livestreamNarrowRoadEncodeData", access_units[0], b"", 0x8),
      *[_mk_msg("livestreamNarrowRoadEncodeData", dup_hdr, au, 0) for au in access_units[1:]],
    ],
    "livestreamCabinEncodeData": [
      _mk_msg("livestreamCabinEncodeData", access_units[0], b"", 0x8),
      *[_mk_msg("livestreamCabinEncodeData", dup_hdr, au, 0) for au in access_units[1:]],
    ],
  }

  class _FakeMessaging:
    @staticmethod
    def sub_sock(name: str, conflate: bool = False):
      del conflate
      return name

    @staticmethod
    def drain_sock(sock: str):
      q = stream_queues.get(sock, [])
      if not q:
        return []
      out = list(q)
      q.clear()
      return out

  param_store: dict[str, int] = {"LivestreamEncoderBitrate": 5_000_000}
  observed_bitrate_during_run: list[int | None] = []

  class _FakeParams:
    def get(self, key: str):
      return param_store.get(key)

    def put(self, key: str, val):
      if key == "LivestreamEncoderBitrate" and (not isinstance(val, int) or isinstance(val, bool)):
        raise TypeError(f"Expected int for {key}, got {type(val).__name__}")
      param_store[key] = val

    def remove(self, key: str):
      param_store.pop(key, None)

  def _fake_popen(*args, **kwargs):
    observed_bitrate_during_run.append(param_store.get("LivestreamEncoderBitrate"))
    return fake_proc

  caps_dir = tmp_path / "caps"
  caps_dir.mkdir()
  import openpilot as real_openpilot
  fake_cereal = SimpleNamespace(messaging=_FakeMessaging)
  fake_params_mod = SimpleNamespace(Params=_FakeParams)
  fake_common = SimpleNamespace(params=fake_params_mod)
  with (
    patch.object(real_openpilot, "cereal", fake_cereal, create=True),
    patch.object(real_openpilot, "common", fake_common, create=True),
    patch.dict(sys.modules, {
      "openpilot.cereal": fake_cereal,
      "openpilot.cereal.messaging": _FakeMessaging,
      "openpilot.common": fake_common,
      "openpilot.common.params": fake_params_mod,
    }),
    patch("subprocess.Popen", side_effect=_fake_popen) as mock_popen,
    patch("tools.sentry.power.terminate_process_group") as mock_term,
  ):
    raw_ts = video._collect_encoderd_ts(
      ["front", "driver"],
      output_dir=caps_dir,
      jpg_map={},
      ts="20261226_220000",
      safe_reason="bump",
      duration_sec=2.0,
      bitrate_bps=1_000_000,
      stop_event=None,
      encoderd_bin=fake_enc,
    )

  assert mock_popen.call_count == 1
  args, kwargs = mock_popen.call_args
  assert args[0] == [str(fake_enc), "--stream"]
  assert kwargs["env"]["STREAM_BITRATE"] == "1000000"
  assert observed_bitrate_during_run == [1_000_000]
  assert param_store.get("LivestreamEncoderBitrate") == 5_000_000
  mock_term.assert_called_once()
  assert set(raw_ts.keys()) == {"front", "driver"}
  assert all(cnt == 40 for _, _, cnt in raw_ts.values())
  # Remux both and ensure duplicate P-frame headers are omitted, PAT appears once, and .ts.tmp cleanup works.
  ffprobe = shutil.which("ffprobe")
  for _cam, (tmp_ts, final_mp4, _cnt) in raw_ts.items():
    assert tmp_ts.parent == caps_dir  # Never written to /tmp
    ts_bytes = tmp_ts.read_bytes()
    assert b"\x67FAKE" not in ts_bytes
    assert b"\x67DUP" not in ts_bytes
    pat_count = sum(
      1
      for off in range(0, len(ts_bytes) - 187, 188)
      if ts_bytes[off] == 0x47 and (((ts_bytes[off + 1] & 0x1F) << 8) | ts_bytes[off + 2]) == 0x0000
    )
    assert pat_count == 1
    remuxed = video._remux_ts_to_mp4(tmp_ts, final_mp4)
    tmp_ts.unlink(missing_ok=True)
    assert remuxed == final_mp4 and final_mp4.is_file()
    assert not tmp_ts.exists()
    if ffprobe:
      r = subprocess.run(
        [ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(final_mp4)],
        capture_output=True, text=True, check=True, timeout=15,
      )
      assert int(r.stdout.strip()) == 40


def test_piped_ffmpeg_evicts_broken_pipe_immediately(tmp_path: Path) -> None:
  import sys
  from types import SimpleNamespace
  import numpy as np
  from tools.sentry import video

  w, h = 640, 360
  raw_nv12 = np.full((h * 3 // 2, w), 120, dtype=np.uint8).tobytes()
  fake_buf = SimpleNamespace(width=w, height=h, stride=w, uv_offset=w * h, data=raw_nv12)

  class _FakeClient:
    def connect(self, _block: bool) -> bool:
      return True

    def recv(self, _timeout_ms: int):
      return fake_buf

  class _FakeVipc:
    @staticmethod
    def available_streams(_name: str, _flag: bool):
      return [0]

    def __call__(self, *_args):
      return _FakeClient()

  broken_stdin = MagicMock()
  broken_stdin.write.side_effect = BrokenPipeError("pipe broke")
  dead_proc = MagicMock(stdin=broken_stdin, returncode=1)
  dead_proc.poll.return_value = None

  fake_vipc_mod = SimpleNamespace(VisionIpcClient=_FakeVipc())
  t0 = time.monotonic()
  with (
    patch.dict(sys.modules, {"msgq": SimpleNamespace(visionipc=fake_vipc_mod), "msgq.visionipc": fake_vipc_mod}),
    patch("tools.sentry.video.get_vision_stream_map", return_value={"front": 0}),
    patch("tools.sentry.video._find_ffmpeg", return_value="/usr/bin/ffmpeg"),
    patch("subprocess.Popen", return_value=dead_proc) as mock_popen,
  ):
    res = video._record_clips_with_piped_ffmpeg(
      cameras=["front"],
      output_dir=tmp_path,
      jpg_map={},
      ts="20261226_220500",
      safe_reason="bump",
      duration_sec=10.0,
      fps=20,
      width=640,
      height=360,
      crf=28,
      stop_event=None,
      connect_timeout_sec=1.0,
    )
  elapsed = time.monotonic() - t0
  assert res == {}
  assert elapsed < 3.0  # Must bail out immediately instead of looping for 10s+
  assert mock_popen.call_count == 1
  assert broken_stdin.write.call_count == 1
  dead_proc.terminate.assert_called_once()


def test_drm_grabber_closes_gem_handle_on_validation_and_map_failure() -> None:
  import ctypes
  from types import SimpleNamespace
  from tools.sentry import remote_view

  # 1) Invalid dimensions after drmModeGetFB must still close the GEM handle.
  grabber = remote_view.DrmScreenGrabber(mock=True)
  grabber._mock = False
  grabber._fd = 42
  bad_fb = remote_view._drmModeFB(fb_id=7, width=0, height=0, pitch=0, bpp=32, depth=24, handle=99)
  bad_ptr = ctypes.pointer(bad_fb)
  grabber._libdrm = SimpleNamespace(
    drmModeGetFB=MagicMock(return_value=bad_ptr),
    drmModeFreeFB=MagicMock(),
    drmPrimeHandleToFD=MagicMock(return_value=-1),
  )
  with patch.object(grabber, "_close_gem_handle") as mock_close:
    with pytest.raises(RuntimeError) as exc1:
      grabber._get_or_map_fb(7)
    assert "Unsupported DRM FB" in str(exc1.value)
    mock_close.assert_called_once_with(99)
    grabber._libdrm.drmModeFreeFB.assert_called_once()

  # 2) Mapping failure (ioctl error) after valid FB must also close the GEM handle.
  good_fb = remote_view._drmModeFB(fb_id=8, width=240, height=536, pitch=960, bpp=32, depth=24, handle=101)
  good_ptr = ctypes.pointer(good_fb)
  grabber._libdrm = SimpleNamespace(
    drmModeGetFB=MagicMock(return_value=good_ptr),
    drmModeFreeFB=MagicMock(),
    drmPrimeHandleToFD=MagicMock(return_value=-1),
  )
  with (
    patch("fcntl.ioctl", side_effect=OSError("map dumb failed")),
    patch.object(grabber, "_close_gem_handle") as mock_close,
  ):
    with pytest.raises(OSError) as exc2:
      grabber._get_or_map_fb(8)
    assert "map dumb failed" in str(exc2.value)
    mock_close.assert_called_once_with(101)
    grabber._libdrm.drmModeFreeFB.assert_called_once()


def test_video_lock_released_before_email_upload(tmp_path: Path) -> None:
  from tools.sentry import sentry_main

  cfg, cfg_path = config.load_config(tmp_path)
  out_dir = Path(cfg["capture"]["output_dir"])
  out_dir.mkdir(parents=True, exist_ok=True)
  jpg = out_dir / "20261227_054258_cabin-motion_driver.jpg"
  mp4 = out_dir / "20261227_054258_cabin-motion_driver.mp4"
  jpg.write_bytes(b"\xff\xd8JPG")
  mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

  ctrl = sentry_main.SentryController(cfg, cfg_path=cfg_path, mock=True)
  lock_free_during_email: list[bool] = []

  def _fake_send_email(*_args, **_kwargs):
    acquired = ctrl._video_lock.acquire(blocking=False)
    lock_free_during_email.append(acquired)
    if acquired:
      ctrl._video_lock.release()
    return {"sent": True, "dry_run": False}

  assert ctrl._video_lock.acquire(blocking=False) is True
  with (
    patch("tools.sentry.sentry_main.record_event_clips", return_value={"driver": mp4}),
    patch("tools.sentry.sentry_main.send_email_alert", side_effect=_fake_send_email),
    patch("tools.sentry.sentry_main.send_ntfy_alert", return_value={"sent": False, "dry_run": True}),
    patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": False, "dry_run": True}),
    patch.object(ctrl, "_enqueue_or_run_notify", wraps=ctrl._enqueue_or_run_notify) as mock_enq,
  ):
    ctrl._spawn_video_clip_locked("cabin-motion", "driver motion=15%", {"driver": jpg}, send_combined_email=True)
    with ctrl._video_thread_lock:
      vt = ctrl._video_thread
    assert vt is not None
    vt.join(timeout=5.0)

  mock_enq.assert_called_once()
  assert lock_free_during_email == [True]
  assert ctrl._video_lock.acquire(blocking=False) is True
  ctrl._video_lock.release()


def test_email_smtp_extracts_envelope_addresses_from_display_names(tmp_path: Path) -> None:
  import email as _email_mod
  import email.policy as _email_policy
  from tools.sentry import email_notifier

  jpg = tmp_path / "20261227_054258_bump_front.jpg"
  jpg.write_bytes(b"\xff\xd8JPG")
  email_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "sender@example.com",
    "password": "pw",
    "from_addr": "Zoompilot Sentry <sender@example.com>",
    "to_addrs": ["Driver <dest@example.com>"],
    "timeout_sec": 10,
  }
  fake_smtp = MagicMock()
  fake_smtp.__enter__.return_value = fake_smtp
  with patch("smtplib.SMTP", return_value=fake_smtp):
    res = email_notifier.send_email_alert(email_cfg, {"front": jpg}, reason="bump")
  assert res["sent"] is True
  env_from, env_to, raw_msg = fake_smtp.sendmail.call_args.args
  assert env_from == "sender@example.com"
  assert env_to == ["dest@example.com"]
  parsed = _email_mod.message_from_bytes(raw_msg, policy=_email_policy.default)
  assert "Zoompilot Sentry <sender@example.com>" in parsed["From"]
  assert "Driver <dest@example.com>" in parsed["To"]


def test_motion_detector_ignores_ae_ir_gain_ramp() -> None:
  import numpy as np
  from tools.sentry.motion import MotionDetector

  det = MotionDetector(config.DEFAULT_CONFIG["motion"])
  # Textured dark cabin (20..90 luma) resembling parked garage IR lighting.
  xs = np.linspace(0.0, 1.0, 320, dtype=np.float32)
  ys = np.linspace(0.0, 1.0, 180, dtype=np.float32)
  base = (20.0 + 70.0 * (0.5 * ys[:, None] + 0.5 * xs[None, :])).astype(np.float32)

  # Confirm raw diff would have exceeded driver_min_changed_pct (1.0%) without gain normalization.
  f_122 = np.clip(base * 1.22, 0.0, 255.0).astype(np.uint8)
  assert float((np.abs(f_122.astype(np.int16) - base.astype(np.int16)) >= 18).mean() * 100.0) > 4.0

  # Ramp by 1.00x -> 1.10x -> 1.22x -> 1.35x: must NOT trigger false cabin-motion.
  for idx, scale in enumerate((1.00, 1.10, 1.22, 1.35)):
    frame = np.clip(base * scale, 0.0, 255.0).astype(np.uint8)
    assert det.process_y_plane("driver", frame, now=float(idx) * 0.4) is None

  # A localized real moving patch on top of the settled frame must still trigger in 2 hits.
  settled = np.clip(base * 1.35, 0.0, 255.0).astype(np.uint8)
  moved1 = settled.copy()
  moved1[60:110, 100:160] = 220
  moved2 = settled.copy()
  moved2[60:110, 120:180] = 220
  assert det.process_y_plane("driver", moved1, now=2.0) is None  # hit 1
  ev = det.process_y_plane("driver", moved2, now=2.4)  # hit 2
  assert ev is not None and ev.camera == "driver"

  # Bright localized intruder (~12% of a luma=36 dark cabin -> gain_ratio ~1.41, luma_shift ~14.9 < 18) MUST still trigger.
  det_dark = MotionDetector(config.DEFAULT_CONFIG["motion"])
  dark_base = np.full((180, 320), 36, dtype=np.uint8)
  intruder1 = dark_base.copy()
  intruder1[40:126, 80:160] = 160  # 86*80 / (180*320) = 11.9%
  intruder2 = dark_base.copy()
  intruder2[40:126, 96:176] = 160
  assert det_dark.process_y_plane("driver", dark_base, now=0.0) is None
  assert det_dark.process_y_plane("driver", intruder1, now=0.4) is None  # hit 1
  ev_dark = det_dark.process_y_plane("driver", intruder2, now=0.8)  # hit 2
  assert ev_dark is not None and ev_dark.camera == "driver"


def test_video_player_uses_output_r_not_fps_filter(tmp_path: Path) -> None:
  from tools.sentry import video

  mp4 = tmp_path / "clip.mp4"
  mp4.write_bytes(b"fake")
  player = video.VideoClipPlayer()
  player._path = mp4
  player._dec_w, player._dec_h = 320, 180
  player._src_fps = 20.0
  player._fps = 12.0

  fake_proc = MagicMock(stdout=MagicMock())
  with (
    patch("tools.sentry.video._find_ffmpeg", return_value="/usr/local/venv/bin/ffmpeg"),
    patch("subprocess.Popen", return_value=fake_proc) as mock_popen,
  ):
    assert player._spawn_ffmpeg() is True
  cmd = mock_popen.call_args.args[0]
  assert "-r" in cmd and cmd[cmd.index("-r") + 1] == "12.00"
  vf_arg = cmd[cmd.index("-vf") + 1]
  assert "fps=" not in vf_arg and "scale=320:180,format=rgba" == vf_arg


def test_camera_ae_tracker_matches_comma4_cold_start_and_jumps() -> None:
  import numpy as np
  from tools.sentry.motion import MotionDetector, _CameraAeTracker

  tr = _CameraAeTracker()
  # Pre-AE boot frames (fid < 10) with constant exposure_time=5 must NEVER mark settled.
  for fid in (1, 2, 3):
    settled, _ = tr.update("driver", fid, 5, 1.00, True, rel_tol=0.05)
    assert settled is False

  # Exact measured Comma 4 dark-garage cold-start sequence (frameId, integLines, gain, highConversionGain).
  ramp = [
    (7, 13, 1.00, True),
    (17, 57, 1.00, True),
    (24, 180, 1.00, True),
    (32, 615, 1.00, True),
    (39, 1466, 1.00, True),
    (46, 2275, 1.12, True),
    (54, 2286, 1.50, True),
    (61, 2233, 1.69, True),
    (68, 2250, 1.69, True),
    (68, 2250, 1.69, True),  # Duplicate frameId must NOT advance stability count.
    (76, 2256, 1.69, True),
  ]
  results = [tr.update("driver", fid, integ, gain, hcg, rel_tol=0.05) for fid, integ, gain, hcg in ramp]
  assert all(settled is False for settled, _ in results[:-1])
  assert results[-1] == (True, False)
  assert tr.is_settled("driver") is True

  # Steady drift (~1.5%) during patrol must NOT flag jumped.
  assert tr.update("driver", 83, 2239, 1.69, True, rel_tol=0.10) == (True, False)
  assert tr.update("driver", 90, 2204, 1.69, True, rel_tol=0.10) == (True, False)

  # Hardware highConversionGain flip MUST flag jumped.
  assert tr.update("driver", 98, 2204, 1.69, False, rel_tol=0.10) == (False, True)
  assert tr.is_settled("driver") is False

  # >=10% integLines*gain jump MUST flag jumped.
  assert tr.update("driver", 105, 2204, 1.69, False, rel_tol=0.10) == (False, False)
  assert tr.update("driver", 112, 1500, 1.69, False, rel_tol=0.10) == (False, True)

  # MotionDetector ties prev_ae strictly to frozen prev_frame:
  # Cumulative +8% then +8% (+16.6% total >= 10%) during hit-1 persistence resets baseline instead of firing.
  det = MotionDetector(config.DEFAULT_CONFIG["motion"])
  base = np.full((180, 320), 40, dtype=np.uint8)
  patch_frame = base.copy()
  patch_frame[60:110, 100:160] = 160
  assert det.process_y_plane("driver", base, now=0.0, ae_state=(1000.0, True)) is None
  assert det.process_y_plane("driver", patch_frame, now=0.4, ae_state=(1080.0, True)) is None  # hit 1, prev_ae stays 1000.0
  # Cumulative EV is 1166 vs frozen 1000 (+16.6% >= 10%) -> resets baseline, NO false motion!
  assert det.process_y_plane("driver", patch_frame, now=0.8, ae_state=(1166.0, True)) is None
  # highConversionGain flip resets baseline immediately too.
  assert det.process_y_plane("driver", patch_frame, now=1.2, ae_state=(1166.0, False)) is None
  assert det.process_y_plane("driver", patch_frame, now=1.6, ae_state=(1166.0, False)) is None


def test_remote_view_exits_on_stdin_pipe_eof_and_reuses_address() -> None:
  import os
  import sys
  import threading
  import time
  from tools.sentry import remote_view

  assert remote_view._ReusableThreadingHTTPServer.allow_reuse_address is True

  r_fd, w_fd = os.pipe()

  class _FakeStdin:
    def fileno(self) -> int:
      return r_fd

  closer = threading.Timer(0.3, lambda: os.close(w_fd))
  t0 = time.monotonic()
  try:
    closer.start()
    with patch.object(sys, "stdin", _FakeStdin()):
      rc = remote_view.main(["--mock", "--port", "0"])
    elapsed = time.monotonic() - t0
  finally:
    closer.cancel()
    try:
      os.close(r_fd)
    except OSError:
      pass
    try:
      os.close(w_fd)
    except OSError:
      pass

  assert rc == 0
  assert elapsed < 3.0


def test_tune_cellular_mtu_clamps_high_mtu_and_enables_probing(tmp_path: Path) -> None:
  from tools.sentry import power

  net_root = tmp_path / "net"
  (net_root / "ppp0").mkdir(parents=True)
  (net_root / "wwan0").mkdir(parents=True)
  ppp_mtu = net_root / "ppp0" / "mtu"
  wwan_mtu = net_root / "wwan0" / "mtu"
  probing = tmp_path / "tcp_mtu_probing"
  ppp_mtu.write_text("1500\n", encoding="utf-8")
  wwan_mtu.write_text("1280\n", encoding="utf-8")
  probing.write_text("0\n", encoding="utf-8")

  # Mock mode must not modify any files.
  mock_res = power.tune_cellular_mtu(mock=True, target_mtu=1400, net_root=net_root, tcp_mtu_probing_path=probing)
  assert mock_res == {"tcp_mtu_probing": "skipped (mock)"}
  assert ppp_mtu.read_text(encoding="utf-8") == "1500\n"
  assert wwan_mtu.read_text(encoding="utf-8") == "1280\n"
  assert probing.read_text(encoding="utf-8") == "0\n"

  # Real mode clamps >1400 MTU and enables tcp_mtu_probing without touching lower MTU.
  res = power.tune_cellular_mtu(mock=False, target_mtu=1400, net_root=net_root, tcp_mtu_probing_path=probing)
  assert res == {"tcp_mtu_probing": "1", "mtu_ppp0": "1400"}
  assert ppp_mtu.read_text(encoding="utf-8").strip() == "1400"
  assert wwan_mtu.read_text(encoding="utf-8").strip() == "1280"
  assert probing.read_text(encoding="utf-8").strip() == "1"

  # Second run is an idempotent no-op.
  assert power.tune_cellular_mtu(mock=False, target_mtu=1400, net_root=net_root, tcp_mtu_probing_path=probing) == {}


def test_read_supply_voltage_resets_internal_panda_once_with_cooldown() -> None:
  import sys
  import types
  from tools.sentry import voltage_guard

  calls = 0

  class FakePanda:
    def __init__(self, **kwargs):
      nonlocal calls
      calls += 1
      if calls == 1:
        raise Exception("failed to connect to panda")
      if calls >= 3:
        raise Exception("failed to connect to panda")

    def __enter__(self):
      return self

    def __exit__(self, *args):
      return False

    def health(self):
      return {"voltage": 13180}

  fake_panda_mod = types.ModuleType("panda")
  fake_panda_mod.Panda = FakePanda

  fake_hw = MagicMock()
  fake_hw.get_voltage.side_effect = FileNotFoundError("no ina231")
  fake_hw_mod = types.ModuleType("openpilot.common.hardware")
  fake_hw_mod.HARDWARE = fake_hw

  prev_ts = voltage_guard._LAST_PANDA_RESET_AT
  voltage_guard._LAST_PANDA_RESET_AT = 0.0
  try:
    with (
      patch.dict(sys.modules, {"panda": fake_panda_mod, "openpilot.common.hardware": fake_hw_mod}),
      patch("tools.sentry.voltage_guard.time.sleep") as mock_sleep,
    ):
      v1 = voltage_guard.read_supply_voltage_v(mock=False)
      assert v1 == 13.18
      assert fake_hw.reset_internal_panda.call_count == 1
      mock_sleep.assert_called_once_with(1.0)

      # Inside cooldown window: must NOT reset internal Panda again.
      v2 = voltage_guard.read_supply_voltage_v(mock=False)
      assert v2 is None
      assert fake_hw.reset_internal_panda.call_count == 1
  finally:
    voltage_guard._LAST_PANDA_RESET_AT = prev_ts


def test_transcode_compact_clip_uses_nostdin_and_cleans_up_on_failure(tmp_path: Path) -> None:
  from tools.sentry import video

  src = tmp_path / "event_front.mp4"
  dst = tmp_path / "event_front_compact.mp4"
  src.write_bytes(b"fake-mp4")

  captured_cmds: list[list[str]] = []

  def fake_run_ok(cmd, **kwargs):
    captured_cmds.append(list(cmd))
    dst.write_bytes(b"\x00" * 1024)
    return subprocess.CompletedProcess(cmd, 0)

  with (
    patch("tools.sentry.video._find_ffmpeg", return_value="/usr/bin/ffmpeg"),
    patch("tools.sentry.video.subprocess.run", side_effect=fake_run_ok),
  ):
    res = video.transcode_compact_clip(src, dst)
  assert res == dst
  assert captured_cmds
  cmd = captured_cmds[0]
  assert "-nostdin" in cmd
  assert "scale=400:224" in cmd
  assert "-r" in cmd and cmd[cmd.index("-r") + 1] == "6"
  assert "fps=" not in " ".join(cmd)

  # Failure path removes partial output and returns None.
  dst2 = tmp_path / "fail_compact.mp4"

  def fake_run_fail(cmd, **kwargs):
    dst2.write_bytes(b"partial")
    return subprocess.CompletedProcess(cmd, 1)

  with (
    patch("tools.sentry.video._find_ffmpeg", return_value="/usr/bin/ffmpeg"),
    patch("tools.sentry.video.subprocess.run", side_effect=fake_run_fail),
  ):
    assert video.transcode_compact_clip(src, dst2) is None
  assert not dst2.exists()


def test_email_notifier_note_timeout_default_and_redacted_error_detail(tmp_path: Path, caplog) -> None:
  import smtplib
  from tools.sentry import config as cfg_mod
  from tools.sentry import email_notifier

  assert cfg_mod.DEFAULT_CONFIG["email"]["timeout_sec"] == 90
  assert cfg_mod.DEFAULT_CONFIG["video"]["compact_upload_fallback"] is True
  assert cfg_mod.DEFAULT_CONFIG["power_and_ui"]["disable_wifi"] is False

  subj, text_body, html_body, _ = email_notifier._build_email_content(
    reason="bump",
    delta_text="+0.4g",
    is_heartbeat=False,
    heartbeat_failed=False,
    failure_detail="",
    images=[],
    videos=[],
    note="Compact LTE preview attached.",
  )
  assert "BUMP" in subj
  assert "Note: Compact LTE preview attached." in text_body
  assert "Compact LTE preview attached." in html_body

  email_cfg = {
    "enabled": True,
    "provider": "smtp",
    "smtp_host": "smtp.example.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "user@example.com",
    "password": "secret",
    "from_addr": "user@example.com",
    "to_addrs": ["dest@example.com"],
  }
  with (
    patch(
      "tools.sentry.email_notifier._send_via_smtp",
      side_effect=smtplib.SMTPServerDisconnected("Connection timed out for user@example.com"),
    ),
    caplog.at_level("WARNING"),
  ):
    res = email_notifier.send_email_alert(email_cfg, {}, reason="bump", mock=False)
  assert res["sent"] is False
  assert res["retryable"] is True
  assert res["timed_out"] is True
  assert "SMTPServerDisconnected" in caplog.text
  assert "timed out" in caplog.text
  assert "user@example.com" not in caplog.text


def test_sentry_slow_lte_compact_and_photo_fallbacks(tmp_path: Path) -> None:
  from tools.sentry import config as cfg_mod
  from tools.sentry.sentry_main import SentryController

  cfg = cfg_mod.deep_merge(cfg_mod.DEFAULT_CONFIG, {
    "capture": {"output_dir": str(tmp_path / "caps"), "cameras": ["front", "driver"], "arming_delay_sec": 0},
    "email": {"enabled": True, "username": "u@e.com", "password": "pw", "from_addr": "u@e.com", "to_addrs": ["d@e.com"]},
    "video": {"enabled": True, "compact_upload_fallback": True, "max_daily_uploads": 25},
  })
  ctrl = SentryController(cfg, cfg_path=tmp_path / "config.json", mock=True)

  front_jpg = tmp_path / "caps" / "ev_front.jpg"
  front_mp4 = tmp_path / "caps" / "ev_front.mp4"
  front_jpg.parent.mkdir(parents=True, exist_ok=True)
  front_jpg.write_bytes(b"jpg")
  front_mp4.write_bytes(b"mp4-full")

  # Case 1: full video times out -> compact transcode succeeds -> budget incremented once.
  email_calls: list[dict[str, object]] = []

  def fake_send_compact(email_cfg, files, **kwargs):
    email_calls.append({"keys": sorted(files.keys()), "note": kwargs.get("note", "")})
    if len(email_calls) == 1:
      return {"sent": False, "dry_run": False, "retryable": True, "timed_out": True, "error": "SMTPServerDisconnected"}
    return {"sent": True, "dry_run": False, "provider": "smtp"}

  def fake_transcode(src, dst, **kwargs):
    dst.write_bytes(b"x" * 2048)
    return dst

  assert ctrl._video_lock.acquire(blocking=False)
  with (
    patch("tools.sentry.sentry_main.record_event_clips", return_value={"front": front_mp4}),
    patch("tools.sentry.sentry_main.send_email_alert", side_effect=fake_send_compact),
    patch("tools.sentry.sentry_main.transcode_compact_clip", side_effect=fake_transcode),
  ):
    ctrl._spawn_video_clip_locked("bump", "+0.5g", {"front": front_jpg}, send_combined_email=True)
    assert ctrl._video_thread is not None
    ctrl._video_thread.join(timeout=5.0)

  assert len(email_calls) == 2
  assert "front_video" in email_calls[1]["keys"]
  assert "Compact LTE preview" in str(email_calls[1]["note"])
  assert ctrl._slow_lte_until > 0
  assert ctrl._video_budget.count_today() == 1

  # Case 2: compact also fails -> photo-only fallback sent, budget NOT incremented.
  email_calls.clear()

  def fake_send_photo_fallback(email_cfg, files, **kwargs):
    email_calls.append({"keys": sorted(files.keys()), "note": kwargs.get("note", "")})
    if "front_video" in files:
      return {"sent": False, "dry_run": False, "retryable": True, "timed_out": True, "error": "SMTPServerDisconnected"}
    return {"sent": True, "dry_run": False, "provider": "smtp"}

  assert ctrl._video_lock.acquire(blocking=False)
  with (
    patch("tools.sentry.sentry_main.record_event_clips", return_value={"front": front_mp4}),
    patch("tools.sentry.sentry_main.send_email_alert", side_effect=fake_send_photo_fallback),
    patch("tools.sentry.sentry_main.transcode_compact_clip", side_effect=fake_transcode),
  ):
    ctrl._spawn_video_clip_locked("bump", "+0.5g", {"front": front_jpg}, send_combined_email=True)
    assert ctrl._video_thread is not None
    ctrl._video_thread.join(timeout=5.0)

  assert len(email_calls) == 2  # skipped full HD because _slow_lte_until is active
  assert email_calls[0]["keys"] == ["front", "front_video"]
  assert email_calls[1]["keys"] == ["front"]
  assert "LTE too slow" in str(email_calls[1]["note"])
  assert ctrl._video_budget.count_today() == 1  # unchanged!


def test_compact_email_photos_resizes_without_modifying_original(tmp_path: Path) -> None:
  from tools.sentry.sentry_main import _compact_email_photos

  orig = tmp_path / "ev_front.jpg"
  img = Image.effect_noise((1280, 720), 64.0).convert("RGB")
  img.save(orig, format="JPEG", quality=92)
  orig_bytes = orig.read_bytes()

  out_dir = tmp_path / "tmp_compact"
  out_dir.mkdir()
  res = _compact_email_photos({"front": orig}, out_dir, max_w=640, quality=60)
  assert "front" in res
  assert res["front"] != orig
  assert res["front"].name == orig.name
  assert orig.read_bytes() == orig_bytes
  assert res["front"].stat().st_size < orig.stat().st_size
  with Image.open(res["front"]) as resized:
    assert resized.width == 640
    assert resized.height == 360


def test_retry_pending_alerts_clears_dedupe_flag(tmp_path: Path) -> None:
  from tools.sentry import config as cfg_mod
  from tools.sentry.sentry_main import SentryController

  cfg = cfg_mod.deep_merge(cfg_mod.DEFAULT_CONFIG, {
    "capture": {"output_dir": str(tmp_path / "caps"), "arming_delay_sec": 0},
  })
  ctrl = SentryController(cfg, cfg_path=tmp_path / "config.json", mock=True)
  assert not ctrl._has_pending_alerts()
  ctrl._retry_enqueued.set()
  ctrl._retry_pending_alerts()
  assert not ctrl._retry_enqueued.is_set()


def test_remote_view_idle_timeout_and_dashboard_safeguards() -> None:
  import urllib.request
  from tools.sentry import remote_view

  assert "visibilitychange" in remote_view._DASHBOARD_HTML
  assert "CLIENT_IDLE_MS" in remote_view._DASHBOARD_HTML
  assert "src=\"/stream.mjpg?fps=5\"" in remote_view._DASHBOARD_HTML
  assert "pauseReason === 'asleep'" in remote_view._DASHBOARD_HTML
  assert "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==" not in remote_view._DASHBOARD_HTML
  assert "BLANK_LANDSCAPE" in remote_view._DASHBOARD_HTML
  assert "width='536' height='240'" in remote_view._DASHBOARD_HTML
  assert "stage-overlay" in remote_view._DASHBOARD_HTML
  assert "Remote View disconnected" in remote_view._DASHBOARD_HTML

  srv = remote_view.RemoteViewServer(host="127.0.0.1", port=0, idle_timeout_sec=0.2, mock=True)
  url = srv.start()
  try:
    srv._last_activity_ts -= 10.0  # force idle timeout expired immediately
    with urllib.request.urlopen(f"{url}/stream.mjpg?fps=10", timeout=2.0) as resp:
      body = resp.read()
    assert resp.status == 200
    assert body == b""  # closed immediately without pushing frames
  finally:
    srv.stop()


def test_compute_fan_power_pct_hysteresis_and_failsafe() -> None:
  from tools.sentry import power

  assert power.compute_fan_power_pct(40.0, 0) == 0
  assert power.compute_fan_power_pct(60.0, 0) == 0
  assert power.compute_fan_power_pct(62.0, 0) == 25
  assert power.compute_fan_power_pct(60.0, 25) == 25
  assert power.compute_fan_power_pct(58.0, 25) == 0
  assert power.compute_fan_power_pct(77.0, 25) == 62
  assert power.compute_fan_power_pct(92.0, 25) == 100
  assert power.compute_fan_power_pct(105.0, 25) == 100
  assert power.compute_fan_power_pct(None, 0) == 30
  assert power.compute_fan_power_pct(None, 25) == 30


def test_read_soc_max_temp_c_sysfs_ignores_lmh_dcvs(tmp_path: Path) -> None:
  from tools.sentry import power

  assert power.read_soc_max_temp_c(mock=True) == 40.0

  zones = {
    "thermal_zone0": ("cpu0-usr", "41200"),
    "thermal_zone1": ("gpu0-usr", "39500"),
    "thermal_zone2": ("pm8998_tz", "37000"),
    "thermal_zone33": ("lmh-dcvs-01", "75000"),
    "thermal_zone99": ("exhaust", "-40000"),
  }
  for name, (ztype, temp) in zones.items():
    zdir = tmp_path / name
    zdir.mkdir()
    (zdir / "type").write_text(f"{ztype}\n", encoding="utf-8")
    (zdir / "temp").write_text(f"{temp}\n", encoding="utf-8")

  assert power.read_soc_max_temp_c(mock=False, thermal_root=tmp_path) == pytest.approx(41.2)

  # Cached temp paths must avoid re-scanning type files on subsequent polls.
  (tmp_path / "thermal_zone0" / "type").unlink()
  assert power.read_soc_max_temp_c(mock=False, thermal_root=tmp_path) == pytest.approx(41.2)

  # Empty / lmh-dcvs-only root returns None so caller engages 30% failsafe.
  empty_root = tmp_path / "empty_zones"
  lmh_dir = empty_root / "thermal_zone33"
  lmh_dir.mkdir(parents=True)
  (lmh_dir / "type").write_text("lmh-dcvs-01\n", encoding="utf-8")
  (lmh_dir / "temp").write_text("75000\n", encoding="utf-8")
  assert power.read_soc_max_temp_c(mock=False, thermal_root=empty_root) is None


def test_sentry_fan_controller_heartbeat_ramp_and_shared_voltage() -> None:
  from tools.sentry import power

  default_fan = power.SentryFanController({})
  assert default_fan._heartbeat_interval_sec <= 0.5
  assert default_fan.enabled is True

  temp_state = [42.0]
  factory_calls = 0

  class _FakePanda:
    def __init__(self) -> None:
      self.power_save_calls: list[int] = []
      self.heartbeats: list[bool] = []
      self.fan_powers: list[int] = []
      self.closed = False

    def set_power_save(self, val: int) -> None:
      self.power_save_calls.append(val)

    def send_heartbeat(self, engaged: bool = False) -> None:
      self.heartbeats.append(engaged)

    def set_fan_power(self, pct: int) -> None:
      self.fan_powers.append(pct)

    def health(self) -> dict[str, int]:
      return {"voltage": 12450}

    def close(self) -> None:
      self.closed = True

  fake_holder: list[_FakePanda] = []

  def _factory() -> _FakePanda:
    nonlocal factory_calls
    factory_calls += 1
    inst = _FakePanda()
    fake_holder.append(inst)
    return inst

  def _wait_for(cond, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      if cond():
        return
      time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")

  fan = power.SentryFanController(
    {"fan_on_demand": True, "fan_on_temp_c": 62.0, "fan_off_temp_c": 58.0, "fan_max_temp_c": 92.0},
    mock=False,
    temp_fn=lambda: temp_state[0],
    panda_factory=_factory,
    heartbeat_interval_sec=0.02,
    temp_poll_interval_sec=0.02,
  )
  fan.start()
  try:
    _wait_for(lambda: bool(fake_holder) and len(fake_holder[0].heartbeats) >= 2 and len(fake_holder[0].fan_powers) >= 1)
    p = fake_holder[0]
    assert factory_calls == 1
    assert p.power_save_calls == [1]
    assert all(hb is False for hb in p.heartbeats)
    assert p.fan_powers[0] == 0
    assert fan.read_voltage_v() == pytest.approx(12.45)
    assert factory_calls == 1

    temp_state[0] = 77.0
    _wait_for(lambda: p.fan_powers[-1] == 62)

    temp_state[0] = 55.0
    _wait_for(lambda: p.fan_powers[-1] == 0)
  finally:
    fan.stop()

  assert fake_holder[0].closed is True
  assert fan.read_voltage_v() is None


def test_sentry_fan_controller_disabled_by_config() -> None:
  from tools.sentry import power

  factory = MagicMock()
  fan = power.SentryFanController({"fan_on_demand": False}, mock=False, panda_factory=factory)
  assert fan.enabled is False
  fan.start()
  try:
    assert fan.read_voltage_v() is None
    assert factory.call_count == 0
  finally:
    fan.stop()


def test_sentry_fan_controller_sanitizes_invalid_temp_config() -> None:
  from tools.sentry import power

  fan = power.SentryFanController(
    {
      "fan_on_demand": True,
      "fan_on_temp_c": None,
      "fan_off_temp_c": "bad",
      "fan_max_temp_c": float("nan"),
    },
    mock=True,
  )
  assert fan._on_temp_c == 62.0
  assert fan._off_temp_c == 58.0
  assert fan._max_temp_c == 92.0


def test_read_supply_voltage_allow_panda_false_skips_panda_and_reset() -> None:
  import sys
  import types
  from tools.sentry import voltage_guard

  fake_panda_cls = MagicMock()
  fake_panda_mod = types.ModuleType("panda")
  fake_panda_mod.Panda = fake_panda_cls

  fake_hw = MagicMock()
  fake_hw.get_voltage.side_effect = FileNotFoundError("no ina231")
  fake_hw_mod = types.ModuleType("openpilot.common.hardware")
  fake_hw_mod.HARDWARE = fake_hw

  with patch.dict(sys.modules, {"panda": fake_panda_mod, "openpilot.common.hardware": fake_hw_mod}):
    assert voltage_guard.read_supply_voltage_v(mock=False, allow_panda=False) is None
    assert fake_panda_cls.call_count == 0
    assert fake_hw.reset_internal_panda.call_count == 0

    fake_hw.get_voltage.side_effect = None
    fake_hw.get_voltage.return_value = 12340
    assert voltage_guard.read_supply_voltage_v(mock=False, allow_panda=False) == pytest.approx(12.34)
    assert fake_panda_cls.call_count == 0
    assert fake_hw.reset_internal_panda.call_count == 0


def test_followup_email_notes_active_video_recording(tmp_path: Path) -> None:
  from tools.sentry import config as cfg_mod
  from tools.sentry.sentry_main import SentryController

  cfg = cfg_mod.deep_merge(cfg_mod.DEFAULT_CONFIG, {
    "capture": {"output_dir": str(tmp_path / "caps"), "arming_delay_sec": 0},
    "video": {"enabled": True},
  })
  ctrl = SentryController(cfg, cfg_path=tmp_path / "config.json", mock=True)
  assert ctrl._video_lock.acquire(blocking=False) is True
  with ctrl._video_thread_lock:
    ctrl._active_video_reason = "bump"

  with (
    patch("tools.sentry.sentry_main.send_email_alert", return_value={"sent": True, "dry_run": False}) as mock_email,
    patch("tools.sentry.sentry_main.send_ntfy_alert", return_value={"sent": False, "dry_run": True}),
    patch("tools.sentry.sentry_main.send_discord_alert", return_value={"sent": False, "dry_run": True}),
  ):
    ctrl._execute_capture("cabin-motion", "driver motion=12%", is_heartbeat=False)

  assert mock_email.call_count == 1
  note = mock_email.call_args.kwargs.get("note", "")
  assert "already in progress" in note
  assert "bump" in note

  ctrl._release_video_lock()
  assert ctrl._active_video_reason == ""
  assert ctrl._video_lock.acquire(blocking=False) is True
  ctrl._video_lock.release()
