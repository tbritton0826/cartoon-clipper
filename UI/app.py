from __future__ import annotations

import os
import json
import ipaddress
import datetime
import re
import shutil
import subprocess
import threading
import time
import uuid
import wave
from pathlib import Path

from flask import Flask, jsonify, request

from UI.facebook_publishing import GraphAPIError, PublishingService, _safe_error
from UI.profile_rules import DEFAULT_PROFILE_DATA, normalize_profiles, resolve_profile


def _peer_in_trusted_ranges(peer: str) -> bool:
    try:
        address = ipaddress.ip_address(peer)
        networks = [ipaddress.ip_network(value.strip(), strict=False)
                    for value in os.environ.get('CARTOON_CLIPPER_TRUSTED_PROXY_CIDRS', '').split(',') if value.strip()]
        return bool(networks) and any(address in network for network in networks)
    except ValueError:
        return False


class TrustedProxyProto:
    """Trust only the scheme header, and only from the original TCP peer."""
    def __init__(self, wrapped):
        self.wrapped = wrapped

    def __call__(self, environ, start_response):
        peer = environ.get('REMOTE_ADDR', '')
        environ['cartoon_clipper.original_peer'] = peer
        trusted_https = (os.environ.get('CARTOON_CLIPPER_TRUST_PROXY') == '1'
                         and _peer_in_trusted_ranges(peer)
                         and environ.get('HTTP_X_FORWARDED_PROTO', '').strip().lower() == 'https')
        environ['cartoon_clipper.trusted_proxy_https'] = trusted_https
        if trusted_https:
            environ['wsgi.url_scheme'] = 'https'
        return self.wrapped(environ, start_response)


app = Flask(__name__)
app.wsgi_app = TrustedProxyProto(app.wsgi_app)
app.config["MAX_CONTENT_LENGTH"] = int(
    os.environ.get("CARTOON_CLIPPER_MAX_UPLOAD_BYTES", 250 * 1024**3)
)

BASE = Path(os.environ.get("CARTOON_CLIPPER_BASE", "/data"))
INPUT = BASE / "Input"
OUTPUT = BASE / "Output"
PROCESSED = BASE / "Processed"
STATUS = BASE / "Status"
CONFIG = BASE / "Config"
WATCHER_LOG = BASE / "watcher.log"
HEARTBEAT = STATUS / "watcher.heartbeat"
SETTINGS_FILE = CONFIG / "settings.json"
PROCESSING_CONFIG = CONFIG / "processing.conf"
PROFILES_FILE = CONFIG / "trimming-profiles.json"
THEME_REFERENCE = BASE / "theme-reference.wav"

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".m4v", ".webm"}
UPLOAD_LOCK = threading.Lock()
SETTINGS_LOCK = threading.Lock()
PROFILES_LOCK = threading.Lock()

DEFAULT_SETTINGS: dict[str, object] = {
    "exclude_theme": True,
    "exclude_credits": True,
    "clip_length": 90,
    "vertical_render": True,
    "output_width": 1080,
    "output_height": 1920,
    "bulk_naming": False,
    "series_name": "",
    "season_number": 1,
    "starting_episode": 1,
}

for directory in (INPUT, OUTPUT, PROCESSED, STATUS, CONFIG):
    directory.mkdir(parents=True, exist_ok=True)


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _bounded_int(value: object, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _even_dimension(value: object, default: int) -> int:
    dimension = _bounded_int(value, default, 240, 7680)
    return dimension if dimension % 2 == 0 else dimension - 1


def _normalize_settings(raw: object) -> dict[str, object]:
    values = raw if isinstance(raw, dict) else {}
    series_name = str(values.get("series_name", "")).strip()
    series_name = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", series_name).strip(" .")
    return {
        "exclude_theme": _as_bool(values.get("exclude_theme"), True),
        "exclude_credits": _as_bool(values.get("exclude_credits"), True),
        "clip_length": _bounded_int(values.get("clip_length"), 90, 10, 3600),
        "vertical_render": _as_bool(values.get("vertical_render"), True),
        "output_width": _even_dimension(values.get("output_width"), 1080),
        "output_height": _even_dimension(values.get("output_height"), 1920),
        "bulk_naming": _as_bool(values.get("bulk_naming"), False),
        "series_name": series_name[:160],
        "season_number": _bounded_int(values.get("season_number"), 1, 0, 999),
        "starting_episode": _bounded_int(values.get("starting_episode"), 1, 0, 9999),
    }


def _atomic_text(path: Path, contents: str) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(contents, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_processing_config(settings: dict[str, object]) -> None:
    _atomic_text(
        PROCESSING_CONFIG,
        "\n".join(
            (
                f"exclude_theme={1 if settings['exclude_theme'] else 0}",
                f"exclude_credits={1 if settings['exclude_credits'] else 0}",
                f"clip_length={settings['clip_length']}",
                f"vertical_render={1 if settings['vertical_render'] else 0}",
                f"output_width={settings['output_width']}",
                f"output_height={settings['output_height']}",
                "",
            )
        ),
    )


def _load_settings() -> dict[str, object]:
    with SETTINGS_LOCK:
        try:
            loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = DEFAULT_SETTINGS
        settings = _normalize_settings(loaded)
        if loaded != settings or not SETTINGS_FILE.exists() or not PROCESSING_CONFIG.exists():
            _atomic_text(SETTINGS_FILE, json.dumps(settings, indent=2) + "\n")
            _write_processing_config(settings)
        return settings


def _save_settings(raw: object) -> dict[str, object]:
    settings = _normalize_settings(raw)
    with SETTINGS_LOCK:
        _atomic_text(SETTINGS_FILE, json.dumps(settings, indent=2) + "\n")
        _write_processing_config(settings)
    return settings


def _load_profiles() -> dict[str, object]:
    with PROFILES_LOCK:
        try:
            loaded = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
            return normalize_profiles(loaded)
        except FileNotFoundError:
            profiles = normalize_profiles(DEFAULT_PROFILE_DATA)
            _atomic_text(PROFILES_FILE, json.dumps(profiles, indent=2) + "\n")
            return profiles
        except (OSError, json.JSONDecodeError, ValueError):
            return normalize_profiles(DEFAULT_PROFILE_DATA)


def _save_profiles(raw: object) -> dict[str, object]:
    profiles = normalize_profiles(raw)
    with PROFILES_LOCK:
        _atomic_text(PROFILES_FILE, json.dumps(profiles, indent=2) + "\n")
    return profiles


_load_settings()
_load_profiles()
FACEBOOK = PublishingService(BASE)


PAGE = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#07111f">
  <title>Cartoon Clipper</title>
  <link rel="manifest" href="/static/cartoon-clipper.webmanifest">
  <link rel="icon" type="image/png" sizes="32x32" href="/static/cartoon-clipper-32.png">
  <link rel="apple-touch-icon" sizes="180x180" href="/static/cartoon-clipper-180.png">
  <style>
    :root {
      color-scheme: dark;
      --bg: #07111f;
      --panel: rgba(17, 31, 49, .78);
      --panel-strong: #102238;
      --line: rgba(159, 184, 214, .16);
      --muted: #8fa4bc;
      --text: #f3f7fb;
      --cyan: #32d4d7;
      --cyan-soft: rgba(50, 212, 215, .13);
      --blue: #5794ff;
      --purple: #9e7cff;
      --green: #4ee3a1;
      --yellow: #ffca6a;
      --red: #ff6f7d;
      --shadow: 0 28px 80px rgba(0, 0, 0, .32);
      --radius: 22px;
    }

    * { box-sizing: border-box; }

    html { min-height: 100%; background: var(--bg); }

    body {
      min-height: 100vh;
      margin: 0;
      color: var(--text);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background:
        radial-gradient(circle at 12% -8%, rgba(56, 136, 255, .22), transparent 32rem),
        radial-gradient(circle at 92% 9%, rgba(123, 78, 255, .17), transparent 31rem),
        linear-gradient(150deg, #07111f 0%, #081522 52%, #07101c 100%);
    }

    button, input, select, textarea { font: inherit; }
    button { color: inherit; }

    .shell {
      width: min(1420px, calc(100% - 40px));
      margin: 0 auto;
      padding: 28px 0 54px;
    }

    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 20px;
      margin-bottom: 32px;
    }

    .brand { display: flex; align-items: center; gap: 14px; }

    .brand-mark {
      display: grid;
      width: 46px;
      height: 46px;
      place-items: center;
      border: 1px solid rgba(129, 229, 238, .4);
      border-radius: 15px;
      background: linear-gradient(145deg, rgba(44, 209, 215, .24), rgba(87, 148, 255, .2));
      box-shadow: inset 0 1px rgba(255,255,255,.12), 0 12px 28px rgba(24, 116, 166, .2);
    }

    .brand-mark svg { width: 26px; height: 26px; }
    .brand-copy strong { display: block; font-size: 17px; letter-spacing: -.02em; }
    .brand-copy span { color: var(--muted); font-size: 12px; }

    .top-actions { display: flex; align-items: center; gap: 10px; }

    .watcher-pill, .ghost-button {
      min-height: 42px;
      border: 1px solid var(--line);
      border-radius: 13px;
      background: rgba(14, 28, 45, .7);
      backdrop-filter: blur(18px);
    }

    .watcher-pill {
      display: flex;
      align-items: center;
      gap: 9px;
      padding: 0 14px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 650;
    }

    .watcher-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--yellow);
      box-shadow: 0 0 0 5px rgba(255, 202, 106, .09);
    }

    .watcher-pill.running .watcher-dot {
      background: var(--green);
      box-shadow: 0 0 0 5px rgba(78, 227, 161, .1), 0 0 15px rgba(78, 227, 161, .45);
    }

    .watcher-pill.stopped .watcher-dot {
      background: var(--red);
      box-shadow: 0 0 0 5px rgba(255, 111, 125, .1);
    }

    .ghost-button {
      display: inline-grid;
      width: 42px;
      padding: 0;
      place-items: center;
      cursor: pointer;
      transition: border-color .2s, background .2s, transform .2s;
    }

    .ghost-button:hover { border-color: rgba(89, 213, 220, .42); background: var(--cyan-soft); }
    .ghost-button:active { transform: scale(.96); }
    .ghost-button svg { width: 18px; height: 18px; }
    .ghost-button.spinning svg { animation: spin .8s linear infinite; }

    .hero {
      display: grid;
      grid-template-columns: minmax(0, 1.5fr) minmax(340px, .85fr);
      gap: 24px;
      align-items: stretch;
      margin-bottom: 24px;
    }

    .hero-copy, .upload-card, .panel, .metric {
      border: 1px solid var(--line);
      box-shadow: var(--shadow);
      backdrop-filter: blur(24px);
    }

    .hero-copy {
      position: relative;
      min-height: 302px;
      padding: 44px;
      overflow: hidden;
      border-radius: 28px;
      background:
        linear-gradient(132deg, rgba(20, 45, 72, .92), rgba(12, 25, 42, .86)),
        var(--panel);
    }

    .hero-copy::after {
      position: absolute;
      right: -95px;
      bottom: -145px;
      width: 380px;
      height: 380px;
      border: 62px solid rgba(60, 211, 216, .07);
      border-radius: 50%;
      content: "";
    }

    .eyebrow {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      margin-bottom: 18px;
      color: #9de7ea;
      font-size: 12px;
      font-weight: 800;
      letter-spacing: .13em;
      text-transform: uppercase;
    }

    .eyebrow::before { width: 24px; height: 1px; background: var(--cyan); content: ""; }

    h1 {
      max-width: 760px;
      margin: 0;
      font-size: clamp(36px, 5vw, 66px);
      line-height: .98;
      letter-spacing: -.055em;
    }

    .gradient-text {
      color: transparent;
      background: linear-gradient(90deg, #70eaeb, #78a9ff 62%, #b397ff);
      background-clip: text;
    }

    .hero-copy p {
      max-width: 650px;
      margin: 22px 0 0;
      color: #aabbd0;
      font-size: 16px;
      line-height: 1.65;
    }

    .upload-card {
      display: flex;
      flex-direction: column;
      padding: 22px;
      border-radius: 28px;
      background: rgba(13, 28, 46, .82);
    }

    .upload-title { display: flex; justify-content: space-between; gap: 16px; margin: 2px 2px 15px; }
    .upload-title strong { font-size: 16px; }
    .upload-title span { color: var(--muted); font-size: 12px; }

    .drop-zone {
      display: grid;
      flex: 1;
      min-height: 170px;
      padding: 24px;
      place-items: center;
      text-align: center;
      border: 1px dashed rgba(112, 211, 222, .38);
      border-radius: 19px;
      background: linear-gradient(145deg, rgba(46, 201, 209, .07), rgba(87, 148, 255, .045));
      transition: border-color .2s, background .2s, transform .2s;
    }

    .drop-zone.dragging {
      border-color: var(--cyan);
      background: rgba(50, 212, 215, .13);
      transform: translateY(-2px);
    }

    .upload-icon {
      display: grid;
      width: 48px;
      height: 48px;
      margin: 0 auto 12px;
      place-items: center;
      border-radius: 15px;
      color: var(--cyan);
      background: var(--cyan-soft);
    }

    .upload-icon svg { width: 24px; height: 24px; }
    .drop-zone strong { display: block; margin-bottom: 5px; font-size: 15px; }
    .drop-zone small { color: var(--muted); line-height: 1.45; }

    .upload-buttons { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 15px; }

    .primary-button, .secondary-button {
      min-height: 46px;
      border-radius: 13px;
      cursor: pointer;
      font-weight: 760;
      transition: transform .16s, box-shadow .2s, border-color .2s;
    }

    .primary-button {
      border: 0;
      color: #031418;
      background: linear-gradient(100deg, #4fe1df, #63b9ff);
      box-shadow: 0 12px 26px rgba(52, 194, 215, .2);
    }

    .secondary-button { border: 1px solid var(--line); background: rgba(255,255,255,.035); }
    .primary-button:hover, .secondary-button:hover { transform: translateY(-1px); }
    .secondary-button:hover { border-color: rgba(91, 214, 220, .45); }
    .hidden-input { display: none; }

    .upload-progress {
      display: none;
      margin-top: 15px;
      padding: 13px;
      border: 1px solid var(--line);
      border-radius: 14px;
      background: rgba(0,0,0,.14);
    }

    .upload-progress.visible { display: block; }
    .progress-copy { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 9px; font-size: 12px; }
    .progress-copy span:first-child { overflow: hidden; color: #c9d6e5; text-overflow: ellipsis; white-space: nowrap; }
    .progress-copy span:last-child { color: var(--cyan); font-weight: 750; }

    .track { height: 8px; overflow: hidden; border-radius: 999px; background: rgba(255,255,255,.07); }
    .fill { width: 0; height: 100%; border-radius: inherit; background: linear-gradient(90deg, var(--cyan), var(--blue), var(--purple)); transition: width .35s ease; }

    .control-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 24px;
      margin-bottom: 24px;
    }

    .control-card {
      padding: 24px;
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: var(--panel);
      box-shadow: var(--shadow);
      backdrop-filter: blur(24px);
    }

    .control-heading {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 20px;
    }

    .control-heading h2 { margin: 0; font-size: 16px; letter-spacing: -.015em; }
    .control-heading p { margin: 5px 0 0; color: var(--muted); font-size: 11px; line-height: 1.5; }
    .saved-label { color: var(--green); font-size: 10px; font-weight: 780; opacity: 0; transition: opacity .2s; }
    .saved-label.visible { opacity: 1; }

    .option-stack { display: grid; gap: 10px; }

    .option-row {
      display: flex;
      min-height: 62px;
      align-items: center;
      justify-content: space-between;
      gap: 18px;
      padding: 12px 14px;
      border: 1px solid rgba(159, 184, 214, .11);
      border-radius: 14px;
      background: rgba(0, 0, 0, .1);
    }

    .option-copy strong { display: block; font-size: 12px; }
    .option-copy span { display: block; margin-top: 4px; color: var(--muted); font-size: 10px; line-height: 1.4; }

    .switch { position: relative; flex: 0 0 auto; width: 44px; height: 24px; }
    .switch input { position: absolute; width: 1px; height: 1px; opacity: 0; }
    .switch-track { position: absolute; inset: 0; border: 1px solid rgba(159,184,214,.2); border-radius: 999px; background: #1b2c40; cursor: pointer; transition: .2s; }
    .switch-track::after { position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%; background: #8296ad; content: ""; transition: .2s; }
    .switch input:checked + .switch-track { border-color: rgba(50,212,215,.5); background: rgba(50,212,215,.24); }
    .switch input:checked + .switch-track::after { left: 23px; background: var(--cyan); box-shadow: 0 0 12px rgba(50,212,215,.35); }
    .switch input:focus-visible + .switch-track { outline: 2px solid var(--blue); outline-offset: 3px; }

    .settings-fields { display: grid; grid-template-columns: minmax(0, 1fr) 120px 140px; gap: 11px; margin-top: 13px; }
    .field { display: grid; gap: 7px; }
    .field label { color: #9fb1c5; font-size: 10px; font-weight: 720; }
    .field input, .field select, .field textarea {
      width: 100%;
      min-height: 42px;
      padding: 0 12px;
      border: 1px solid var(--line);
      border-radius: 11px;
      outline: 0;
      color: var(--text);
      background: rgba(2, 11, 20, .38);
      transition: border-color .2s, box-shadow .2s;
    }
    .field textarea { min-height: 76px; padding-top: 10px; resize: vertical; }
    .field input:focus, .field select:focus, .field textarea:focus { border-color: rgba(50,212,215,.55); box-shadow: 0 0 0 3px rgba(50,212,215,.08); }
    .field input:disabled, .field select:disabled { opacity: .42; cursor: not-allowed; }

    .profile-card { grid-column: 1 / -1; }
    .profile-toolbar { display: grid; grid-template-columns: minmax(220px, 1fr) auto auto; gap: 10px; align-items: end; }
    .profile-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-top: 16px; }
    .profile-grid .wide { grid-column: span 2; }
    .profile-section { margin-top: 16px; padding: 15px; border: 1px solid var(--line); border-radius: 15px; background: rgba(0,0,0,.1); }
    .profile-section-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
    .profile-section-head strong { font-size: 12px; }
    .override-list { display: grid; gap: 10px; }
    .override-row { display: grid; grid-template-columns: minmax(140px, 1.2fr) 1fr 90px 90px 1fr 110px auto; gap: 8px; align-items: end; padding: 10px; border: 1px solid rgba(159,184,214,.1); border-radius: 12px; }
    .profile-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 15px; }
    .danger-button { border-color: rgba(255,111,125,.32); color: #ff9aa4; }
    .profile-help { margin: 10px 0 0; color: var(--muted); font-size: 10px; line-height: 1.5; }

    .facebook-card { margin-bottom: 24px; padding: 22px; border-radius: var(--radius); background: var(--panel); }
    .facebook-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 18px; margin-bottom: 18px; }
    .facebook-heading h2 { margin: 0; font-size: 16px; }
    .facebook-heading p { margin: 5px 0 0; color: var(--muted); font-size: 11px; line-height: 1.5; }
    .facebook-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(320px, .9fr); gap: 16px; }
    .facebook-box { padding: 16px; border: 1px solid var(--line); border-radius: 15px; background: rgba(0,0,0,.1); }
    .facebook-box h3 { margin: 0 0 12px; font-size: 12px; }
    .facebook-token-row { display: grid; grid-template-columns: minmax(130px, .55fr) minmax(0, 1fr) auto; gap: 9px; }
    .facebook-token-row input { min-width: 0; min-height: 42px; padding: 0 12px; border: 1px solid var(--line); border-radius: 11px; color: var(--text); background: rgba(2,11,20,.38); }
    #source-form label { display: grid; gap: 5px; color: var(--muted); font-size: 11px; }
    #source-form label:has(input[type="checkbox"]) { display: flex; align-items: center; gap: 8px; }
    #source-form input:not([type="checkbox"]), #source-form select, #source-form textarea, #facebook-caption, #facebook-source-filter, #facebook-state-filter { box-sizing: border-box; width: 100%; min-width: 0; min-height: 38px; padding: 8px 10px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: #101d2d; }
    #source-form textarea { min-height: 72px; resize: vertical; }
    #facebook-caption { max-width: 260px; }
    .facebook-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 11px; }
    .facebook-identity { margin-top: 12px; padding: 11px 12px; border-radius: 11px; color: var(--muted); background: rgba(255,255,255,.03); font-size: 11px; line-height: 1.55; }
    .facebook-identity strong { color: var(--text); }
    .facebook-options { display: grid; gap: 10px; }
    .facebook-option { display: flex; align-items: center; justify-content: space-between; gap: 15px; padding: 10px 11px; border: 1px solid rgba(159,184,214,.1); border-radius: 12px; }
    .facebook-option span { color: var(--muted); font-size: 10px; }
    .facebook-option select { min-height: 38px; padding: 0 9px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: #101d2d; }
    .facebook-stats { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 9px; margin-top: 16px; }
    .facebook-stat { padding: 12px; border: 1px solid rgba(159,184,214,.1); border-radius: 12px; background: rgba(0,0,0,.1); }
    .facebook-stat span { display: block; color: var(--muted); font-size: 9px; text-transform: uppercase; letter-spacing: .07em; }
    .facebook-stat strong { display: block; margin-top: 6px; font-size: 18px; }
    .facebook-lists { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(280px, .7fr); gap: 16px; margin-top: 16px; }
    .facebook-list { max-height: 410px; overflow: auto; }
    .facebook-item { padding: 12px 2px; border-bottom: 1px solid rgba(159,184,214,.1); }
    .facebook-item:last-child { border-bottom: 0; }
    .facebook-item-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
    .facebook-item-name { min-width: 0; overflow: hidden; font-size: 11px; font-weight: 750; text-overflow: ellipsis; white-space: nowrap; }
    .facebook-item-meta { margin-top: 5px; color: var(--muted); font-size: 9px; line-height: 1.45; }
    .facebook-item-error { margin-top: 6px; color: #ff9aa4; font-size: 9px; line-height: 1.45; }
    .facebook-item-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 9px; }
    .facebook-item-actions .small-button { min-height: 30px; padding: 0 9px; }
    .rights-confirm { display: flex; align-items: center; gap: 7px; color: #b9c9da; font-size: 9px; }
    .facebook-progress { margin-top: 8px; }

    .review-panel { grid-column: 2 / -1; display: grid; grid-template-columns: repeat(3, minmax(90px, 1fr)) auto; gap: 8px; align-items: end; margin-top: 9px; padding: 10px; border: 1px solid rgba(255,202,106,.28); border-radius: 12px; background: rgba(255,202,106,.07); }
    .review-panel label { display: grid; gap: 5px; color: var(--muted); font-size: 9px; }
    .review-panel input { width: 100%; min-height: 34px; padding: 0 9px; border: 1px solid var(--line); border-radius: 9px; color: var(--text); background: rgba(2,11,20,.5); }

    .reference-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      margin-top: 13px;
      padding: 12px 14px;
      border: 1px solid rgba(159, 184, 214, .11);
      border-radius: 14px;
      background: rgba(0, 0, 0, .1);
    }
    .reference-status { display: flex; align-items: center; gap: 9px; color: var(--muted); font-size: 11px; }
    .reference-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--red); }
    .reference-status.ready .reference-dot { background: var(--green); box-shadow: 0 0 10px rgba(78,227,161,.38); }
    .small-button { min-height: 36px; padding: 0 12px; border: 1px solid var(--line); border-radius: 10px; background: rgba(255,255,255,.04); cursor: pointer; font-size: 10px; font-weight: 780; }
    .small-button:hover { border-color: rgba(50,212,215,.45); }

    .naming-preview {
      margin-top: 13px;
      padding: 13px 14px;
      overflow: hidden;
      border: 1px solid rgba(158,124,255,.2);
      border-radius: 13px;
      color: #c8d5e4;
      background: rgba(158,124,255,.07);
      font: 11px/1.55 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 24px; }

    .metric {
      position: relative;
      min-height: 128px;
      padding: 21px;
      overflow: hidden;
      border-radius: 19px;
      background: var(--panel);
    }

    .metric::after {
      position: absolute;
      right: -21px;
      bottom: -35px;
      width: 100px;
      height: 100px;
      border-radius: 50%;
      background: var(--metric-color, rgba(80, 200, 210, .12));
      filter: blur(1px);
      content: "";
    }

    .metric-label { color: var(--muted); font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .08em; }
    .metric-value { display: block; margin-top: 14px; font-size: 34px; font-weight: 780; letter-spacing: -.04em; }
    .metric-note { display: block; margin-top: 3px; color: #7890aa; font-size: 11px; }

    .workspace { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(330px, .8fr); gap: 24px; }

    .panel {
      overflow: hidden;
      border-radius: var(--radius);
      background: var(--panel);
    }

    .panel-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 18px;
      padding: 22px 24px;
      border-bottom: 1px solid var(--line);
    }

    .panel-title { display: flex; align-items: center; gap: 12px; }
    .panel-title-icon { display: grid; width: 36px; height: 36px; place-items: center; border-radius: 11px; color: var(--cyan); background: var(--cyan-soft); }
    .panel-title-icon svg { width: 18px; height: 18px; }
    .panel-title h2 { margin: 0; font-size: 16px; letter-spacing: -.015em; }
    .panel-title p { margin: 3px 0 0; color: var(--muted); font-size: 11px; }
    .panel-count { padding: 6px 10px; border: 1px solid var(--line); border-radius: 999px; color: var(--muted); font-size: 11px; font-weight: 750; }

    .pipeline-summary { padding: 20px 24px; border-bottom: 1px solid var(--line); background: rgba(0,0,0,.1); }
    .pipeline-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 10px; font-size: 12px; }
    .pipeline-row span:first-child { color: #c4d2e2; }
    .pipeline-row span:last-child { color: var(--cyan); font-weight: 800; }

    .job-list, .output-list { padding: 8px 12px 14px; }

    .job {
      display: grid;
      grid-template-columns: 44px minmax(0, 1fr) auto;
      gap: 14px;
      align-items: center;
      padding: 16px 12px;
      border-bottom: 1px solid rgba(159, 184, 214, .1);
    }

    .job:last-child { border-bottom: 0; }

    .job-icon {
      display: grid;
      width: 42px;
      height: 42px;
      place-items: center;
      border-radius: 12px;
      color: var(--blue);
      background: rgba(87, 148, 255, .1);
    }

    .job-icon svg { width: 18px; height: 18px; }
    .job-main { min-width: 0; }
    .job-name { overflow: hidden; margin-bottom: 7px; font-size: 13px; font-weight: 720; text-overflow: ellipsis; white-space: nowrap; }
    .job-meta { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; color: var(--muted); font-size: 11px; }
    .job-meta .separator { width: 3px; height: 3px; border-radius: 50%; background: #61778f; }
    .job .track { height: 6px; }

    .status-badge {
      min-width: 82px;
      padding: 7px 10px;
      text-align: center;
      border: 1px solid var(--line);
      border-radius: 999px;
      font-size: 10px;
      font-weight: 850;
      letter-spacing: .05em;
      text-transform: uppercase;
    }

    .status-processing { border-color: rgba(50,212,215,.3); color: var(--cyan); background: var(--cyan-soft); }
    .status-review { border-color: rgba(255,202,106,.35); color: var(--yellow); background: rgba(255,202,106,.1); }
    .status-completed { border-color: rgba(78,227,161,.28); color: var(--green); background: rgba(78,227,161,.09); }
    .status-failed { border-color: rgba(255,111,125,.3); color: var(--red); background: rgba(255,111,125,.09); }
    .status-queued { color: var(--yellow); background: rgba(255,202,106,.08); }

    .right-column { display: flex; min-width: 0; flex-direction: column; gap: 24px; }

    .output-row {
      display: grid;
      grid-template-columns: 38px minmax(0, 1fr) auto;
      gap: 11px;
      align-items: center;
      padding: 13px 10px;
      border-bottom: 1px solid rgba(159, 184, 214, .1);
    }

    .output-row:last-child { border-bottom: 0; }
    .output-icon { display: grid; width: 36px; height: 36px; place-items: center; border-radius: 10px; color: var(--purple); background: rgba(158,124,255,.1); }
    .output-icon svg { width: 17px; height: 17px; }
    .output-name { overflow: hidden; font-size: 12px; font-weight: 700; text-overflow: ellipsis; white-space: nowrap; }
    .output-meta { margin-top: 4px; color: var(--muted); font-size: 10px; }
    .clip-count { color: #b9c9da; font-size: 11px; font-weight: 760; }

    .log-box {
      max-height: 208px;
      padding: 16px 18px;
      overflow: auto;
      color: #a9bdd1;
      background: rgba(2, 10, 18, .6);
      font: 11px/1.7 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      white-space: pre-wrap;
    }

    .empty {
      display: grid;
      min-height: 190px;
      padding: 30px;
      place-items: center;
      text-align: center;
      color: var(--muted);
    }

    .empty svg { width: 34px; height: 34px; margin-bottom: 10px; color: #4f6d8c; }
    .empty strong { display: block; margin-bottom: 5px; color: #b7c6d6; font-size: 13px; }
    .empty span { font-size: 11px; line-height: 1.5; }

    .toast-stack { position: fixed; z-index: 20; right: 22px; bottom: 22px; display: grid; width: min(380px, calc(100% - 44px)); gap: 10px; }
    .toast { padding: 14px 16px; border: 1px solid var(--line); border-radius: 14px; color: #dce7f2; background: rgba(14, 29, 47, .96); box-shadow: var(--shadow); animation: toast-in .25s ease; font-size: 12px; }
    .toast.error { border-color: rgba(255,111,125,.35); }
    .toast.success { border-color: rgba(78,227,161,.3); }

    @keyframes spin { to { transform: rotate(360deg); } }
    @keyframes toast-in { from { opacity: 0; transform: translateY(10px); } }

    @media (max-width: 1000px) {
      .hero, .workspace, .control-grid { grid-template-columns: 1fr; }
      .hero-copy { min-height: 260px; }
      .right-column { display: grid; grid-template-columns: 1fr 1fr; }
      .profile-grid { grid-template-columns: 1fr 1fr; }
      .override-row { grid-template-columns: repeat(3, minmax(100px, 1fr)); }
      .facebook-grid, .facebook-lists { grid-template-columns: 1fr; }
    }

    @media (max-width: 720px) {
      .shell { width: min(100% - 24px, 1420px); padding-top: 16px; }
      .topbar { align-items: flex-start; margin-bottom: 20px; }
      .brand-copy span { display: none; }
      .watcher-pill { max-width: 150px; }
      .hero-copy { min-height: auto; padding: 30px 24px; }
      .hero-copy p { font-size: 14px; }
      .metrics { grid-template-columns: 1fr 1fr; }
      .metric { min-height: 112px; padding: 17px; }
      .metric-value { font-size: 28px; }
      .right-column { grid-template-columns: 1fr; }
      .job { grid-template-columns: 38px minmax(0, 1fr); gap: 11px; }
      .job-icon { width: 38px; height: 38px; }
      .status-badge { grid-column: 2; justify-self: start; margin-top: -4px; }
      .upload-buttons { grid-template-columns: 1fr; }
      .settings-fields { grid-template-columns: 1fr 1fr; }
      .settings-fields .field:first-child { grid-column: 1 / -1; }
      .reference-row { align-items: flex-start; flex-direction: column; }
      .profile-toolbar, .profile-grid, .override-row, .review-panel { grid-template-columns: 1fr; }
      .profile-grid .wide, .review-panel { grid-column: auto; }
      .facebook-heading { flex-direction: column; }
      .facebook-stats { grid-template-columns: 1fr 1fr; }
      .facebook-token-row { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <main class="shell">
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M6.5 4.5h11a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2h-11a2 2 0 0 1-2-2v-11a2 2 0 0 1 2-2Z"/><path d="m10 8.5 5.5 3.5-5.5 3.5v-7Z"/><path d="M8 2.5v4M16 2.5v4M8 17.5v4M16 17.5v4M2.5 8h4M17.5 8h4M2.5 16h4M17.5 16h4"/></svg>
        </div>
        <div class="brand-copy"><strong>Cartoon Clipper</strong><span>Automated episode processing</span></div>
      </div>
      <div class="top-actions">
        <div id="watcher-pill" class="watcher-pill">
          <span class="watcher-dot"></span>
          <span id="watcher-label">Checking watcher…</span>
        </div>
        <button id="refresh-button" class="ghost-button" type="button" title="Refresh status" aria-label="Refresh status">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 7v5h-5"/><path d="M19 12a7 7 0 1 1-2.05-4.95L20 10"/></svg>
        </button>
      </div>
    </header>

    <section class="hero">
      <div class="hero-copy">
        <span class="eyebrow">Automatic clip pipeline</span>
        <h1>Drop in an episode.<br><span class="gradient-text">Get clean clips.</span></h1>
        <p>Upload complete episodes, choose exactly what should be removed, apply clean sequential names, and follow every step from the queue to finished clips.</p>
      </div>

      <aside class="upload-card">
        <div class="upload-title"><strong>Add episodes</strong><span>MP4, MKV, MOV, AVI</span></div>
        <div id="drop-zone" class="drop-zone">
          <div>
            <div class="upload-icon">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 16V4M7.5 8.5 12 4l4.5 4.5"/><path d="M5 14v4a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-4"/></svg>
            </div>
            <strong>Drag and drop episodes here</strong>
            <small>Files are added to the watched input queue after the upload completes.</small>
          </div>
        </div>
        <div class="upload-buttons">
          <button id="file-button" class="primary-button" type="button">Choose episodes</button>
          <button id="folder-button" class="secondary-button" type="button">Choose folder</button>
        </div>
        <input id="file-input" class="hidden-input" type="file" accept="video/*,.mkv" multiple>
        <input id="folder-input" class="hidden-input" type="file" accept="video/*,.mkv" webkitdirectory directory multiple>
        <div id="upload-progress" class="upload-progress">
          <div class="progress-copy"><span id="upload-label">Preparing upload…</span><span id="upload-percent">0%</span></div>
          <div class="track"><div id="upload-fill" class="fill"></div></div>
        </div>
      </aside>
    </section>

    <section class="control-grid" aria-label="Processing controls">
      <article class="control-card">
        <header class="control-heading">
          <div><h2>Clip options</h2><p>These choices are saved and applied to every new upload.</p></div>
          <span id="settings-saved" class="saved-label">Saved</span>
        </header>
        <div class="option-stack">
          <div class="option-row">
            <div class="option-copy"><strong>Remove opening theme</strong><span>Detect and leave the opening out of generated clips.</span></div>
            <label class="switch"><input id="exclude-theme" type="checkbox"><span class="switch-track"></span></label>
          </div>
          <div class="option-row">
            <div class="option-copy"><strong>Remove ending credits</strong><span>Stop clipping when the detected credit sequence begins.</span></div>
            <label class="switch"><input id="exclude-credits" type="checkbox"><span class="switch-track"></span></label>
          </div>
          <div class="option-row">
            <div class="option-copy"><strong>Vertical 9:16 rendering</strong><span>Center the original frame over an enlarged blurred background.</span></div>
            <label class="switch"><input id="vertical-render" type="checkbox"><span class="switch-track"></span></label>
          </div>
        </div>
        <div class="settings-fields">
          <div class="field">
            <label for="clip-length">Clip length in seconds</label>
            <input id="clip-length" type="number" min="10" max="3600" step="1" value="90">
          </div>
          <div class="field">
            <label for="output-width">Output width</label>
            <input id="output-width" type="number" min="240" max="7680" step="2" value="1080">
          </div>
          <div class="field">
            <label for="output-height">Output height</label>
            <input id="output-height" type="number" min="240" max="7680" step="2" value="1920">
          </div>
        </div>
        <div class="reference-row">
          <div id="reference-status" class="reference-status"><span class="reference-dot"></span><span id="reference-label">Checking theme reference…</span></div>
          <button id="reference-button" class="small-button" type="button">Upload reference WAV</button>
          <input id="reference-input" class="hidden-input" type="file" accept="audio/wav,.wav">
        </div>
      </article>

      <article class="control-card">
        <header class="control-heading">
          <div><h2>Bulk episode naming</h2><p>Rename the selected files in natural order before they enter the queue.</p></div>
          <label class="switch"><input id="bulk-naming" type="checkbox"><span class="switch-track"></span></label>
        </header>
        <div class="settings-fields">
          <div class="field">
            <label for="series-name">Series name</label>
            <input id="series-name" type="text" maxlength="160" placeholder="American Dragon: Jake Long">
          </div>
          <div class="field">
            <label for="season-number">Season</label>
            <input id="season-number" type="number" min="0" max="999" step="1" value="1">
          </div>
          <div class="field">
            <label for="starting-episode">Starting episode</label>
            <input id="starting-episode" type="number" min="0" max="9999" step="1" value="1">
          </div>
        </div>
        <div id="naming-preview" class="naming-preview">Original filenames will be preserved.</div>
      </article>

      <article class="control-card profile-card">
        <header class="control-heading">
          <div><h2>Show trimming profiles</h2><p>Match a series name, then apply automatic, manual, or disabled opening and credit trims. Episode overrides take priority.</p></div>
          <span id="profiles-saved" class="saved-label">Saved</span>
        </header>
        <div class="profile-toolbar">
          <div class="field">
            <label for="profile-select">Profile</label>
            <select id="profile-select"></select>
          </div>
          <button id="profile-new" class="small-button" type="button">New profile</button>
          <button id="profile-delete" class="small-button danger-button" type="button">Delete profile</button>
        </div>
        <div class="profile-grid">
          <div class="field wide"><label for="profile-name">Profile name</label><input id="profile-name" maxlength="160" placeholder="ChalkZone"></div>
          <div class="field wide"><label for="profile-match">Series name contains</label><input id="profile-match" maxlength="160" placeholder="ChalkZone"></div>
          <div class="field"><label for="profile-opening-mode">Opening theme mode</label><select id="profile-opening-mode"><option value="automatic">Automatic</option><option value="manual">Manual start/end</option><option value="disabled">Disabled</option></select></div>
          <div class="field"><label for="profile-opening-start">Opening start (seconds)</label><input id="profile-opening-start" type="number" min="0" step="0.001"></div>
          <div class="field"><label for="profile-opening-end">Opening end (seconds)</label><input id="profile-opening-end" type="number" min="0" step="0.001"></div>
          <div class="field"><label for="profile-credits-mode">Ending credits mode</label><select id="profile-credits-mode"><option value="automatic">Automatic</option><option value="manual_start">Manual start</option><option value="final_duration">Remove final duration</option><option value="disabled">Disabled</option></select></div>
          <div class="field"><label id="profile-credits-value-label" for="profile-credits-value">Credits value (seconds)</label><input id="profile-credits-value" type="number" min="0" step="0.001"></div>
          <div class="option-row"><div class="option-copy"><strong>Profile enabled</strong><span>Apply this profile when the filename matches.</span></div><label class="switch"><input id="profile-enabled" type="checkbox"><span class="switch-track"></span></label></div>
        </div>
        <div class="profile-section">
          <div class="profile-section-head"><strong>Episode-specific overrides</strong><button id="override-add" class="small-button" type="button">Add override</button></div>
          <div id="override-list" class="override-list"></div>
          <p class="profile-help">Episode matching is case-insensitive and checks the final queued filename. Use values such as S01E07 or a full episode title.</p>
        </div>
        <div class="profile-actions"><button id="profile-save" class="primary-button" type="button">Save trimming profiles</button></div>
      </article>
    </section>

    <section class="facebook-card" aria-labelledby="sources-title">
      <header class="facebook-heading"><div><h2 id="sources-title">Authorized Sources</h2><p>Authorize only material you own or have documented distribution rights for. Paths are relative to Input.</p></div></header>
      <div class="facebook-grid"><div class="facebook-box">
        <div class="facebook-options" id="source-form">
          <label>Source name <input id="source-name" type="text"></label>
          <label>Scope <select id="source-scope"><option value="folder">Folder</option><option value="file">Individual video</option><option value="episode">Episode</option><option value="series">Series with listed episodes</option></select></label>
          <label>Path relative to Input <input id="source-path" type="text" placeholder="My Videos"></label>
          <label>Rights basis <select id="source-rights"><option value="original">Original content</option><option value="public_domain">Public domain</option><option value="licensed">Creative Commons / licensed</option><option value="written_permission">Written permission</option><option value="other_documented">Other documented rights</option></select></label>
          <label>License or permission reference <input id="source-reference" type="text"></label>
          <label>Authorized by <input id="source-authorizer" type="text"></label>
          <label>Authorization date <input id="source-date" type="date"></label>
          <label>Expiration (optional) <input id="source-expires" type="date"></label>
          <label>Series name (optional) <input id="source-series" type="text"></label>
          <label>Licensed episode paths, one per line (series only) <textarea id="source-episodes"></textarea></label>
          <label>Caption template (optional) <input id="source-caption" type="text"></label>
          <label>Priority <input id="source-priority" type="number" value="0"></label>
          <label><input id="source-recursive" type="checkbox"> Include subfolders</label>
          <label><input id="source-auto" type="checkbox"> Allow automatic publishing</label>
          <div class="facebook-actions"><button id="source-save" type="button" class="primary-button">Add source</button><button id="source-cancel" type="button" class="small-button">Clear</button></div>
        </div>
      </div><div class="facebook-box"><h3>Source authorizations</h3><div id="sources-list" class="facebook-list"></div></div></div>
    </section>
    <section class="facebook-card" aria-labelledby="facebook-title">
      <header class="facebook-heading">
        <div><h2 id="facebook-title">Facebook Publishing</h2><p>Approve authorized clips, then publish compatible Reel segments to your connected Page through Meta's official Graph API.</p></div>
        <span id="facebook-connection-badge" class="status-badge status-queued">Disconnected</span>
      </header>
      <div class="facebook-grid">
        <div class="facebook-box">
          <h3>Page connection</h3>
          <div class="facebook-token-row">
            <input id="facebook-page-id" type="text" inputmode="numeric" autocomplete="off" placeholder="Page ID (optional for first connection)" aria-label="Facebook Page ID">
            <input id="facebook-token" type="password" autocomplete="new-password" spellcheck="false" placeholder="Paste Page Access Token" aria-label="Facebook Page Access Token">
            <button id="facebook-connect" class="primary-button" type="button">Connect or replace token</button>
          </div>
          <div class="facebook-actions">
            <button id="facebook-test" class="small-button" type="button">Test connection</button>
            <button id="facebook-disconnect" class="small-button danger-button" type="button">Disconnect</button>
          </div>
          <div id="facebook-identity" class="facebook-identity">No Facebook credential is stored. Tokens are encrypted and never returned to this page.</div>
        </div>
        <div class="facebook-box">
          <h3>Publishing controls</h3>
          <div class="facebook-options">
            <div class="facebook-option"><div class="option-copy"><strong>Automatic uploading</strong><span>Off by default. Only approved, rights-confirmed clips are eligible.</span></div><label class="switch"><input id="facebook-auto" type="checkbox"><span class="switch-track"></span></label></div>
            <div class="facebook-option"><div class="option-copy"><strong>Publishing mode</strong><span>Approved Sources publishes only under active source authorization.</span></div><select id="facebook-mode"><option value="manual">Manual</option><option value="review_first">Review First</option><option value="approved_sources">Approved Sources</option></select></div>
            <div class="facebook-option"><div class="option-copy"><strong>Processing automation</strong><span>Pause starting new processing and scheduled uploads; current jobs finish.</span></div><button id="facebook-automation" class="small-button" type="button">Pause automation</button></div>
            <div class="facebook-option"><div class="option-copy"><strong>Default caption</strong><span>Available: {series}, {episode}, {title}, {part}, {total_parts}, {date}, {source}</span></div><input id="facebook-caption" type="text"><button id="facebook-save-caption" class="small-button" type="button">Save</button></div>
            <div class="facebook-option"><div class="option-copy"><strong>Upload frequency</strong><span>Time between confirmed publications.</span></div><select id="facebook-frequency"><option value="900">15 minutes</option><option value="1800">30 minutes</option><option value="3600">1 hour</option><option value="7200">2 hours</option><option value="10800">3 hours</option><option value="14400">4 hours</option><option value="21600">6 hours</option><option value="43200">12 hours</option><option value="86400">Daily</option></select></div>
            <div class="facebook-option"><div class="option-copy"><strong>Maximum Reel length</strong><span id="facebook-reel-limit-note">Meta currently documents up to 60 seconds. A 90-second authorized manual trial must succeed before unattended 90-second publishing.</span></div><select id="facebook-reel-limit"><option value="60">60 seconds (documented)</option><option value="90">90 seconds (manual trial first)</option></select></div>
            <div class="facebook-option"><div class="option-copy"><strong>Publishing queue</strong><span id="facebook-pause-copy">Queue is running.</span></div><button id="facebook-pause" class="small-button" type="button">Pause queue</button></div>
          </div>
        </div>
      </div>
      <div class="facebook-stats">
        <div class="facebook-stat"><span>Next upload</span><strong id="facebook-next">Off</strong></div>
        <div class="facebook-stat"><span>Needs approval</span><strong id="facebook-approval">0</strong></div>
        <div class="facebook-stat"><span>Waiting</span><strong id="facebook-waiting">0</strong></div>
        <div class="facebook-stat"><span>Published</span><strong id="facebook-published">0</strong></div>
        <div class="facebook-stat"><span>Failed</span><strong id="facebook-failed">0</strong></div>
      </div>
      <div id="facebook-current" class="facebook-identity facebook-progress">No active Facebook upload.</div>
      <div id="facebook-last-published" class="facebook-item-meta">No confirmed Facebook publication yet.</div>
      <div class="facebook-lists">
        <div class="facebook-box"><div class="profile-section-head"><strong>Publishing queue</strong><button id="facebook-refresh" class="small-button" type="button">Refresh</button></div><label>Filter source <select id="facebook-source-filter"><option value="">All sources</option></select></label><label>State <select id="facebook-state-filter"><option value="">All states</option><option value="discovered">Needs approval</option><option value="queued">Queued</option><option value="failed">Failed</option><option value="published">Published</option></select></label><div class="facebook-actions"><button id="facebook-select-all" class="small-button" type="button">Select visible</button><button id="facebook-bulk-approve" class="small-button" type="button">Approve eligible</button><button id="facebook-bulk-pause" class="small-button" type="button">Pause selected</button><button id="facebook-bulk-resume" class="small-button" type="button">Resume selected</button><button id="facebook-bulk-skip" class="small-button" type="button">Skip selected</button><button id="facebook-bulk-remove" class="small-button" type="button">Remove from queue</button><button id="facebook-queue-authorized" class="small-button" type="button">Queue authorized</button></div><div id="facebook-queue" class="facebook-list"></div></div>
        <div class="facebook-box"><div class="profile-section-head"><strong>Publishing history</strong></div><div id="facebook-history" class="facebook-list"></div></div>
      </div>
    </section>

    <section class="metrics" aria-label="Pipeline summary">
      <article class="metric" style="--metric-color: rgba(255,202,106,.12)"><span class="metric-label">Waiting</span><strong id="metric-waiting" class="metric-value">—</strong><span class="metric-note">episodes in queue</span></article>
      <article class="metric" style="--metric-color: rgba(50,212,215,.12)"><span class="metric-label">Processing</span><strong id="metric-processing" class="metric-value">—</strong><span class="metric-note">active jobs</span></article>
      <article class="metric" style="--metric-color: rgba(78,227,161,.11)"><span class="metric-label">Completed</span><strong id="metric-completed" class="metric-value">—</strong><span class="metric-note">episodes finished</span></article>
      <article class="metric" style="--metric-color: rgba(158,124,255,.12)"><span class="metric-label">Clips created</span><strong id="metric-clips" class="metric-value">—</strong><span class="metric-note">output video files</span></article>
    </section>

    <section class="workspace">
      <article class="panel">
        <header class="panel-header">
          <div class="panel-title">
            <span class="panel-title-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h10"/></svg></span>
            <div><h2>Processing queue</h2><p>Live progress for every uploaded episode</p></div>
          </div>
          <span id="job-count" class="panel-count">0 jobs</span>
        </header>
        <div class="pipeline-summary">
          <div class="pipeline-row"><span id="pipeline-label">Pipeline is idle</span><span id="pipeline-percent">0%</span></div>
          <div class="track"><div id="pipeline-fill" class="fill"></div></div>
        </div>
        <div id="job-list" class="job-list"></div>
      </article>

      <div class="right-column">
        <article class="panel">
          <header class="panel-header">
            <div class="panel-title">
              <span class="panel-title-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 7.5h6l2 2h8v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-11Z"/><path d="M4 7.5v-2a2 2 0 0 1 2-2h4l2 2h6"/></svg></span>
              <div><h2>Recent output</h2><p>Finished clip folders</p></div>
            </div>
            <span id="output-count" class="panel-count">0 folders</span>
          </header>
          <div id="output-list" class="output-list"></div>
        </article>

        <article class="panel">
          <header class="panel-header">
            <div class="panel-title">
              <span class="panel-title-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m7 8-4 4 4 4M11 17h10"/></svg></span>
              <div><h2>Watcher log</h2><p>Latest processing messages</p></div>
            </div>
          </header>
          <div id="log-box" class="log-box">Waiting for status…</div>
        </article>
      </div>
    </section>
  </main>

  <div id="toast-stack" class="toast-stack" aria-live="polite"></div>

  <script>
    const icons = {
      video: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3V9Z"/></svg>',
      folder: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 7h7l2 2h9v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/></svg>',
      empty: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 5h16v14H4z"/><path d="m9 9 6 3-6 3V9Z"/></svg>'
    };

    const videoExtensions = new Set(['mp4', 'mkv', 'mov', 'avi', 'm4v', 'webm']);
    const $ = (id) => document.getElementById(id);
    let refreshTimer;
    let uploadInProgress = false;
    let settingsLoaded = false;
    let settingsSaveTimer;
    let profiles = [];
    let selectedProfileId = '';
    let facebookData = null;

    function escapeHtml(value) {
      return String(value ?? '').replace(/[&<>'"]/g, (char) => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char]));
    }

    function formatBytes(bytes) {
      if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
      const units = ['B', 'KB', 'MB', 'GB', 'TB'];
      const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
      return `${(bytes / Math.pow(1024, index)).toFixed(index > 1 ? 1 : 0)} ${units[index]}`;
    }

    function relativeTime(epoch) {
      if (!epoch) return 'just now';
      const seconds = Math.max(0, Math.round(Date.now() / 1000 - epoch));
      if (seconds < 10) return 'just now';
      if (seconds < 60) return `${seconds}s ago`;
      if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
      if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
      return `${Math.floor(seconds / 86400)}d ago`;
    }

    function toast(message, type = '') {
      const node = document.createElement('div');
      node.className = `toast ${type}`;
      node.textContent = message;
      $('toast-stack').appendChild(node);
      setTimeout(() => node.remove(), 5200);
    }

    function emptyState(title, copy) {
      return `<div class="empty"><div>${icons.empty}<strong>${escapeHtml(title)}</strong><span>${escapeHtml(copy)}</span></div></div>`;
    }

    function renderWatcher(watcher) {
      const pill = $('watcher-pill');
      pill.classList.remove('running', 'stopped');
      pill.classList.add(watcher.state === 'running' ? 'running' : 'stopped');
      $('watcher-label').textContent = watcher.label;
      pill.title = watcher.detail || '';
    }

    function safeSeriesName(value) {
      return String(value || '')
        .replace(/[\x00-\x1f<>:"/\\|?*]+/g, '_')
        .replace(/^[ .]+|[ .]+$/g, '')
        .slice(0, 160);
    }

    function currentSettings() {
      return {
        exclude_theme: $('exclude-theme').checked,
        exclude_credits: $('exclude-credits').checked,
        clip_length: Math.max(10, Math.min(3600, Number.parseInt($('clip-length').value, 10) || 90)),
        vertical_render: $('vertical-render').checked,
        output_width: Math.max(240, Math.min(7680, (Number.parseInt($('output-width').value, 10) || 1080) & ~1)),
        output_height: Math.max(240, Math.min(7680, (Number.parseInt($('output-height').value, 10) || 1920) & ~1)),
        bulk_naming: $('bulk-naming').checked,
        series_name: safeSeriesName($('series-name').value.trim()),
        season_number: Math.max(0, Math.min(999, Number.parseInt($('season-number').value, 10) || 0)),
        starting_episode: Math.max(0, Math.min(9999, Number.parseInt($('starting-episode').value, 10) || 0))
      };
    }

    function episodeName(settings, episode) {
      const season = String(settings.season_number).padStart(2, '0');
      const number = String(episode).padStart(2, '0');
      return `${settings.series_name || 'Series Name'} - S${season}E${number}`;
    }

    function renderNamingPreview() {
      const settings = currentSettings();
      const enabled = settings.bulk_naming;
      ['series-name', 'season-number', 'starting-episode'].forEach((id) => { $(id).disabled = !enabled; });
      $('naming-preview').textContent = enabled
        ? `Next file: ${episodeName(settings, settings.starting_episode)}.ext`
        : 'Original filenames will be preserved.';
    }

    function renderVerticalOptions() {
      const disabled = !$('vertical-render').checked;
      $('output-width').disabled = disabled;
      $('output-height').disabled = disabled;
    }

    function showSaved() {
      const label = $('settings-saved');
      label.classList.add('visible');
      setTimeout(() => label.classList.remove('visible'), 1600);
    }

    async function saveSettings(showConfirmation = true) {
      if (!settingsLoaded) return;
      try {
        const response = await fetch('/api/settings', {
          method: 'PUT',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(currentSettings())
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || 'Could not save settings.');
        if (showConfirmation) showSaved();
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    function queueSettingsSave() {
      renderNamingPreview();
      renderVerticalOptions();
      clearTimeout(settingsSaveTimer);
      settingsSaveTimer = setTimeout(() => saveSettings(), 450);
    }

    async function loadSettings() {
      try {
        const response = await fetch('/api/settings', {cache: 'no-store'});
        if (!response.ok) throw new Error(`Settings request failed (${response.status})`);
        const settings = await response.json();
        $('exclude-theme').checked = Boolean(settings.exclude_theme);
        $('exclude-credits').checked = Boolean(settings.exclude_credits);
        $('clip-length').value = settings.clip_length;
        $('vertical-render').checked = Boolean(settings.vertical_render);
        $('output-width').value = settings.output_width;
        $('output-height').value = settings.output_height;
        $('bulk-naming').checked = Boolean(settings.bulk_naming);
        $('series-name').value = settings.series_name || '';
        $('season-number').value = settings.season_number;
        $('starting-episode').value = settings.starting_episode;
        settingsLoaded = true;
        renderNamingPreview();
        renderVerticalOptions();
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    function numberOrNull(value) {
      if (value === '' || value === null || value === undefined) return null;
      const parsed = Number.parseFloat(value);
      return Number.isFinite(parsed) ? parsed : null;
    }

    function blankProfile() {
      return {
        id: `profile-${Date.now()}-${Math.random().toString(16).slice(2)}`,
        enabled: true,
        name: 'New profile',
        series_match: '',
        opening: {mode: 'automatic', start: null, end: null},
        credits: {mode: 'automatic', start: null, final_duration: null},
        episode_overrides: []
      };
    }

    function selectedProfile() {
      return profiles.find((profile) => profile.id === selectedProfileId) || null;
    }

    function overrideMarkup(override, index) {
      const opening = override.opening || {mode: 'inherit', start: null, end: null};
      const credits = override.credits || {mode: 'inherit', start: null, final_duration: null};
      const creditValue = credits.mode === 'manual_start' ? credits.start : credits.final_duration;
      return `<div class="override-row" data-index="${index}">
        <div class="field"><label>Episode filename contains</label><input class="override-match" maxlength="160" value="${escapeHtml(override.episode_match || '')}"></div>
        <div class="field"><label>Opening mode</label><select class="override-opening-mode">
          ${['inherit','automatic','manual','disabled'].map((mode) => `<option value="${mode}"${opening.mode === mode ? ' selected' : ''}>${mode.replace('_',' ')}</option>`).join('')}
        </select></div>
        <div class="field"><label>Open start</label><input class="override-opening-start" type="number" min="0" step="0.001" value="${opening.start ?? ''}"></div>
        <div class="field"><label>Open end</label><input class="override-opening-end" type="number" min="0" step="0.001" value="${opening.end ?? ''}"></div>
        <div class="field"><label>Credits mode</label><select class="override-credits-mode">
          ${['inherit','automatic','manual_start','final_duration','disabled'].map((mode) => `<option value="${mode}"${credits.mode === mode ? ' selected' : ''}>${mode.replace('_',' ')}</option>`).join('')}
        </select></div>
        <div class="field"><label>Credits value</label><input class="override-credits-value" type="number" min="0" step="0.001" value="${creditValue ?? ''}"></div>
        <button class="small-button danger-button override-remove" type="button" aria-label="Remove episode override">Remove</button>
      </div>`;
    }

    function updateProfileModeControls() {
      const openingManual = $('profile-opening-mode').value === 'manual';
      $('profile-opening-start').disabled = !openingManual;
      $('profile-opening-end').disabled = !openingManual;
      const creditsMode = $('profile-credits-mode').value;
      const creditsNeedsValue = ['manual_start', 'final_duration'].includes(creditsMode);
      $('profile-credits-value').disabled = !creditsNeedsValue;
      $('profile-credits-value-label').textContent = creditsMode === 'final_duration'
        ? 'Remove final duration (seconds)'
        : 'Credits start (seconds)';
      document.querySelectorAll('.override-row').forEach((row) => {
        const overrideOpeningManual = row.querySelector('.override-opening-mode').value === 'manual';
        row.querySelector('.override-opening-start').disabled = !overrideOpeningManual;
        row.querySelector('.override-opening-end').disabled = !overrideOpeningManual;
        const overrideCreditsMode = row.querySelector('.override-credits-mode').value;
        row.querySelector('.override-credits-value').disabled = !['manual_start', 'final_duration'].includes(overrideCreditsMode);
      });
    }

    function renderProfileSelect() {
      $('profile-select').innerHTML = profiles.length
        ? profiles.map((profile) => `<option value="${escapeHtml(profile.id)}"${profile.id === selectedProfileId ? ' selected' : ''}>${escapeHtml(profile.name)}</option>`).join('')
        : '<option value="">No profiles</option>';
      $('profile-delete').disabled = !profiles.length;
    }

    function renderProfileEditor() {
      const profile = selectedProfile();
      const disabled = !profile;
      ['profile-name','profile-match','profile-opening-mode','profile-opening-start','profile-opening-end','profile-credits-mode','profile-credits-value','profile-enabled','override-add']
        .forEach((id) => { $(id).disabled = disabled; });
      if (!profile) {
        $('profile-name').value = '';
        $('profile-match').value = '';
        $('override-list').innerHTML = '';
        return;
      }
      $('profile-name').value = profile.name || '';
      $('profile-match').value = profile.series_match || '';
      $('profile-enabled').checked = Boolean(profile.enabled);
      $('profile-opening-mode').value = profile.opening?.mode || 'automatic';
      $('profile-opening-start').value = profile.opening?.start ?? '';
      $('profile-opening-end').value = profile.opening?.end ?? '';
      $('profile-credits-mode').value = profile.credits?.mode || 'automatic';
      $('profile-credits-value').value = profile.credits?.mode === 'manual_start'
        ? (profile.credits?.start ?? '')
        : (profile.credits?.final_duration ?? '');
      $('override-list').innerHTML = (profile.episode_overrides || []).map(overrideMarkup).join('');
      updateProfileModeControls();
    }

    function collectOverrides() {
      return Array.from(document.querySelectorAll('.override-row')).map((row) => {
        const openingMode = row.querySelector('.override-opening-mode').value;
        const creditsMode = row.querySelector('.override-credits-mode').value;
        const creditsValue = numberOrNull(row.querySelector('.override-credits-value').value);
        return {
          episode_match: row.querySelector('.override-match').value.trim(),
          opening: {
            mode: openingMode,
            start: openingMode === 'manual' ? numberOrNull(row.querySelector('.override-opening-start').value) : null,
            end: openingMode === 'manual' ? numberOrNull(row.querySelector('.override-opening-end').value) : null
          },
          credits: {
            mode: creditsMode,
            start: creditsMode === 'manual_start' ? creditsValue : null,
            final_duration: creditsMode === 'final_duration' ? creditsValue : null
          }
        };
      });
    }

    function captureProfileEditor() {
      const profile = selectedProfile();
      if (!profile) return;
      const openingMode = $('profile-opening-mode').value;
      const creditsMode = $('profile-credits-mode').value;
      const creditsValue = numberOrNull($('profile-credits-value').value);
      profile.name = $('profile-name').value.trim();
      profile.series_match = $('profile-match').value.trim();
      profile.enabled = $('profile-enabled').checked;
      profile.opening = {
        mode: openingMode,
        start: openingMode === 'manual' ? numberOrNull($('profile-opening-start').value) : null,
        end: openingMode === 'manual' ? numberOrNull($('profile-opening-end').value) : null
      };
      profile.credits = {
        mode: creditsMode,
        start: creditsMode === 'manual_start' ? creditsValue : null,
        final_duration: creditsMode === 'final_duration' ? creditsValue : null
      };
      profile.episode_overrides = collectOverrides();
    }

    async function loadProfiles() {
      try {
        const response = await fetch('/api/profiles', {cache: 'no-store'});
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || 'Could not load trimming profiles.');
        profiles = Array.isArray(payload.profiles) ? payload.profiles : [];
        selectedProfileId = profiles[0]?.id || '';
        renderProfileSelect();
        renderProfileEditor();
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    async function saveProfiles() {
      captureProfileEditor();
      try {
        const response = await fetch('/api/profiles', {
          method: 'PUT',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({version: 1, profiles})
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || 'Could not save trimming profiles.');
        profiles = payload.profiles || [];
        if (!profiles.some((profile) => profile.id === selectedProfileId)) selectedProfileId = profiles[0]?.id || '';
        renderProfileSelect();
        renderProfileEditor();
        const label = $('profiles-saved');
        label.classList.add('visible');
        setTimeout(() => label.classList.remove('visible'), 1600);
        toast('Trimming profiles saved.', 'success');
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    async function facebookRequest(path, options = {}) {
      const response = await fetch(path, {...options, headers: {...(options.headers || {}), 'X-Cartoon-Clipper': 'dashboard'}});
      let payload = {};
      try { payload = await response.json(); } catch (_error) { /* handled below */ }
      if (!response.ok) throw new Error(payload.error || `Facebook request failed (${response.status}).`);
      facebookData = payload;
      renderFacebook(payload);
      return payload;
    }

    function facebookStateClass(state) {
      if (state === 'published' || state === 'connected') return 'completed';
      if (state === 'failed' || state === 'expired' || state === 'authorization_error') return 'failed';
      if (['preparing','starting','initialized','uploading','uploaded','publishing'].includes(state)) return 'processing';
      return 'queued';
    }

    function facebookClipLabel(clip) {
      const segment = clip.segment_count > 1 ? ` · Reel ${clip.segment_index}/${clip.segment_count}` : '';
      return `${clip.name}${segment}`;
    }

    function facebookQueueItem(clip, index, reorderable) {
      const needsApproval = !clip.approved;
      const failed = clip.state === 'failed' || clip.state === 'retry_wait';
      const active = ['preparing','starting','initialized','uploading','uploaded','publishing'].includes(clip.state);
      const error = clip.last_error ? `<div class="facebook-item-error">${escapeHtml(clip.last_error)}</div>` : '';
      const progress = active ? `<div class="track facebook-progress"><div class="fill" style="width:${Math.max(0, Math.min(100, clip.progress || 0))}%"></div></div>` : '';
      let actions = '';
      if (needsApproval) {
        actions = `<label class="rights-confirm"><input class="facebook-rights" type="checkbox"> I confirm this clip is authorized for distribution</label><button class="small-button facebook-approve" type="button">Approve &amp; queue</button>`;
      } else if (failed) {
        actions = clip.retry_allowed ? `<button class="small-button facebook-retry" type="button">Retry / check status</button>` : '<span class="facebook-item-meta">Review the uncertain request in Meta. Automatic retry is blocked.</span>';
      } else if (clip.resume_uploaded_allowed) {
        actions = `<button class="small-button facebook-resume-upload" type="button">Resume publication of existing upload</button><span class="facebook-item-meta">Checks Meta first; this may publish the approved clip.</span>`;
      } else if (clip.state === 'queued') {
        const position = reorderable.indexOf(clip.id);
        actions = `<button class="small-button facebook-up" type="button" ${position <= 0 ? 'disabled' : ''}>Move up</button><button class="small-button facebook-down" type="button" ${position < 0 || position >= reorderable.length - 1 ? 'disabled' : ''}>Move down</button><button class="small-button facebook-publish-now" type="button">Publish now</button>`;
      }
      if (clip.meta_video_id) actions += `<button class="small-button facebook-check-session" type="button">Check Meta status</button>`;
      if (clip.authorization_details) actions += `<button class="small-button facebook-auth-details" type="button">Authorization details</button>`;
      return `<div class="facebook-item" data-clip-id="${clip.id}" data-index="${index}">
        <div class="facebook-item-head"><label><input class="facebook-select" type="checkbox" aria-label="Select clip"> <span class="facebook-item-name" title="${escapeHtml(facebookClipLabel(clip))}">${escapeHtml(facebookClipLabel(clip))}</span></label><span class="status-badge status-${facebookStateClass(clip.state)}">${escapeHtml(clip.state.replace('_',' '))}${clip.queue_hold ? ' · held' : ''}</span></div>
        <div class="facebook-item-meta">${Math.round(clip.segment_duration)} seconds · queue position ${clip.position}${clip.meta_video_id ? ` · Meta video ${escapeHtml(clip.meta_video_id)}` : ''}${clip.next_attempt_at ? ` · retry ${relativeTime(clip.next_attempt_at)}` : ''}</div>${error}${progress}
        <div class="facebook-item-actions">${actions}</div>
      </div>`;
    }

    function renderFacebook(data) {
      if (!data?.connection) return;
      const connection = data.connection;
      const badge = $('facebook-connection-badge');
      badge.className = `status-badge status-${facebookStateClass(connection.state)}`;
      badge.textContent = connection.connected ? 'Connected' : connection.state.replace('_', ' ');
      const expiration = connection.expiration_known
        ? `Token expires ${new Date(connection.token_expires_at * 1000).toLocaleString()}`
        : 'Token expiration is not available without an optional Meta App access token.';
      if (!$('facebook-page-id').value && connection.page_id) $('facebook-page-id').value = connection.page_id;
      $('facebook-identity').innerHTML = connection.connected
        ? `<strong>${escapeHtml(connection.page_name)}</strong><br>Page ID ${escapeHtml(connection.page_id)} · ${escapeHtml(expiration)}${connection.last_connection_test_at ? `<br>Last connection test ${new Date(connection.last_connection_test_at * 1000).toLocaleString()}` : ''}${connection.error ? `<br>${escapeHtml(connection.error)}` : ''}`
        : `No active Facebook connection.${connection.error ? ` ${escapeHtml(connection.error)}` : ''} Tokens are encrypted and never returned to this page.`;
      $('facebook-test').disabled = !connection.credential_present;
      $('facebook-disconnect').disabled = !connection.credential_present;
      $('facebook-auto').disabled = !connection.connected;
      $('facebook-auto').checked = Boolean(data.settings.auto_enabled);
      $('facebook-mode').value = data.settings.publishing_mode || 'manual';
      if (document.activeElement !== $('facebook-caption')) $('facebook-caption').value = data.settings.default_caption || '';
      $('facebook-frequency').value = String(data.settings.frequency_seconds);
      $('facebook-reel-limit').value = String(data.settings.reel_max_seconds || 60);
      $('facebook-reel-limit-note').textContent = data.settings.reel_90_verified
        ? 'A 90-second manual Reel was confirmed by Meta. The selected limit applies to newly discovered clips; existing queue entries keep their plan.'
        : 'Meta currently documents up to 60 seconds. Try one authorized original or licensed 90-second clip with Publish now before unattended 90-second publishing.';
      $('facebook-pause').textContent = data.settings.paused ? 'Resume queue' : 'Pause queue';
      $('facebook-automation').textContent = data.settings.automation_paused ? 'Resume automation' : 'Pause automation';
      $('facebook-pause-copy').textContent = data.settings.paused ? 'Queue is paused.' : 'Queue is running.';
      $('facebook-next').textContent = !data.settings.auto_enabled ? 'Off' : data.settings.paused || data.settings.automation_paused ? 'Paused' : data.settings.next_scheduled_at ? new Date(data.settings.next_scheduled_at * 1000).toLocaleString() : 'Waiting';
      $('facebook-approval').textContent = data.counts.approval;
      $('facebook-waiting').textContent = data.counts.waiting;
      $('facebook-published').textContent = data.counts.published;
      $('facebook-failed').textContent = data.counts.failed;
      $('facebook-current').textContent = data.current
        ? `${facebookClipLabel(data.current)} · ${data.current.state.replace('_',' ')} · ${data.current.progress}%`
        : 'No active Facebook upload.';
      $('facebook-last-published').textContent = data.history.length ? `Last confirmed publication: ${new Date(data.history[0].published_at * 1000).toLocaleString()}` : 'No confirmed Facebook publication yet.';
      const reorderable = data.queue.filter((clip) => clip.approved && !['failed','skipped'].includes(clip.state)).map((clip) => clip.id);
      const checkedRights = new Set([...$('facebook-queue').querySelectorAll('.facebook-rights:checked')].map((box) => box.closest('[data-clip-id]').dataset.clipId));
      const selectedClips = new Set([...$('facebook-queue').querySelectorAll('.facebook-select:checked')].map((box) => box.closest('[data-clip-id]').dataset.clipId));
      const sourceFilter = $('facebook-source-filter').value;
      const stateFilter = $('facebook-state-filter').value;
      const shownQueue = data.queue.filter((clip) => (!sourceFilter || String(clip.authorization_id) === sourceFilter) && (!stateFilter || clip.state === stateFilter));
      const shownHistory = data.history.filter((clip) => (!sourceFilter || String(clip.authorization_id) === sourceFilter) && (!stateFilter || stateFilter === 'published'));
      $('facebook-queue').innerHTML = shownQueue.length
        ? shownQueue.map((clip, index) => facebookQueueItem(clip, index, reorderable)).join('')
        : emptyState('No publishing clips yet', 'Validated master clips will be discovered without changing the originals.');
      $('facebook-queue').querySelectorAll('.facebook-rights').forEach((box) => { box.checked = checkedRights.has(box.closest('[data-clip-id]').dataset.clipId); });
      $('facebook-queue').querySelectorAll('.facebook-select').forEach((box) => { box.checked = selectedClips.has(box.closest('[data-clip-id]').dataset.clipId); });
      $('facebook-history').innerHTML = shownHistory.length ? shownHistory.map((clip) => `<div class="facebook-item">
        <div class="facebook-item-name">${escapeHtml(facebookClipLabel(clip))}</div>
        <div class="facebook-item-meta">Published ${new Date(clip.published_at * 1000).toLocaleString()} · Video ${escapeHtml(clip.meta_video_id || '')}${clip.meta_post_id ? ` · Post ${escapeHtml(clip.meta_post_id)}` : ''}</div>
      </div>`).join('') : emptyState('No Facebook history', 'Meta-confirmed publications will appear here.');
    }

    async function loadFacebook(manual = false) {
      try {
        await facebookRequest('/api/facebook', {cache: 'no-store'});
      } catch (error) {
        if (manual) toast(error.message, 'error');
      }
    }

    async function saveFacebookSettings(overrides = {}) {
      if (!facebookData) return;
      try {
        await facebookRequest('/api/facebook/settings', {
          method: 'PUT',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            auto_enabled: $('facebook-auto').checked,
            paused: facebookData.settings.paused,
            frequency_seconds: Number.parseInt($('facebook-frequency').value, 10),
            reel_max_seconds: Number.parseInt($('facebook-reel-limit').value, 10),
            ...overrides
          })
        });
      } catch (error) {
        toast(error.message, 'error');
        loadFacebook();
      }
    }

    async function facebookClipAction(clipId, action, body = null) {
      try {
        await facebookRequest(`/api/facebook/clips/${clipId}/${action}`, {
          method: 'POST',
          headers: body ? {'Content-Type': 'application/json'} : undefined,
          body: body ? JSON.stringify(body) : undefined
        });
        toast(action === 'approve' ? 'Clip approved for Facebook.' : action === 'retry' ? 'Retry queued.' : 'Publish-now request queued.', 'success');
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    async function reorderFacebook(clipId, direction) {
      if (!facebookData) return;
      const ids = facebookData.queue.filter((clip) => clip.approved && !['failed','skipped'].includes(clip.state)).map((clip) => clip.id);
      const index = ids.indexOf(clipId);
      const other = index + direction;
      if (index < 0 || other < 0 || other >= ids.length) return;
      [ids[index], ids[other]] = [ids[other], ids[index]];
      try {
        await facebookRequest('/api/facebook/reorder', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({clip_ids: ids})});
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    function renderReference(reference) {
      const status = $('reference-status');
      status.classList.toggle('ready', Boolean(reference?.installed));
      $('reference-label').textContent = reference?.installed
        ? `Theme reference ready · ${formatBytes(reference.size)}`
        : 'Theme reference is not installed';
      $('reference-button').textContent = reference?.installed ? 'Replace reference WAV' : 'Upload reference WAV';
    }

    async function uploadThemeReference(file) {
      if (!file) return;
      if (!file.name.toLowerCase().endsWith('.wav')) {
        toast('Select a WAV audio file.', 'error');
        return;
      }
      const form = new FormData();
      form.append('reference', file, file.name);
      $('reference-button').disabled = true;
      $('reference-button').textContent = 'Uploading…';
      try {
        const response = await fetch('/api/theme-reference', {method: 'POST', body: form});
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || 'Reference upload failed.');
        renderReference(payload.reference);
        toast('Theme reference updated.', 'success');
      } catch (error) {
        toast(error.message, 'error');
      } finally {
        $('reference-button').disabled = false;
        $('reference-input').value = '';
      }
    }

    function reviewMarkup(job) {
      if (job.state !== 'review') return '';
      const review = job.review || {};
      return `<div class="review-panel" data-name="${escapeHtml(job.name)}">
        <label>Opening start<input class="review-opening-start" type="number" min="0" step="0.001" value="${escapeHtml(review.opening_start || '')}" ${review.opening_start === '' ? 'disabled' : ''}></label>
        <label>Opening end<input class="review-opening-end" type="number" min="0" step="0.001" value="${escapeHtml(review.opening_end || '')}" ${review.opening_end === '' ? 'disabled' : ''}></label>
        <label>Credits start<input class="review-credits-start" type="number" min="0" step="0.001" value="${escapeHtml(review.credits_start || '')}" ${review.credits_start === '' ? 'disabled' : ''}></label>
        <button class="small-button review-approve" type="button">Approve trim</button>
      </div>`;
    }

    async function approveTrim(panel) {
      const filename = panel.dataset.name;
      const value = (selector) => {
        const input = panel.querySelector(selector);
        return input && !input.disabled && input.value !== '' ? Number.parseFloat(input.value) : null;
      };
      try {
        const response = await fetch(`/api/jobs/${encodeURIComponent(filename)}/trim-review`, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            opening_start: value('.review-opening-start'),
            opening_end: value('.review-opening-end'),
            credits_start: value('.review-credits-start')
          })
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || 'Could not approve the trim.');
        toast('Trim timing approved and returned to the queue.', 'success');
        refreshStatus();
      } catch (error) {
        toast(error.message, 'error');
      }
    }

    function renderJobs(jobs, summary) {
      $('job-count').textContent = `${jobs.length} ${jobs.length === 1 ? 'job' : 'jobs'}`;
      if (!jobs.length) {
        $('job-list').innerHTML = emptyState('Queue is clear', 'Upload an episode to start automatic clipping.');
      } else {
        $('job-list').innerHTML = jobs.map((job) => {
          const state = ['processing', 'review', 'completed', 'failed', 'queued'].includes(job.state) ? job.state : 'queued';
          return `<div class="job">
            <div class="job-icon">${icons.video}</div>
            <div class="job-main">
              <div class="job-name" title="${escapeHtml(job.name)}">${escapeHtml(job.name)}</div>
              <div class="job-meta"><span>${escapeHtml(job.stage)}</span><span class="separator"></span><span>${formatBytes(job.size)}</span><span class="separator"></span><span>${relativeTime(job.updated)}</span></div>
              <div class="track"><div class="fill" style="width:${Math.max(0, Math.min(100, job.progress))}%"></div></div>
            </div>
            <span class="status-badge status-${state}">${escapeHtml(state)}</span>
            ${reviewMarkup(job)}
          </div>`;
        }).join('');
      }

      const active = jobs.filter((job) => job.state === 'processing');
      const waiting = jobs.filter((job) => job.state === 'queued');
      const review = jobs.filter((job) => job.state === 'review');
      const progress = active.length
        ? Math.round(active.reduce((total, job) => total + job.progress, 0) / active.length)
        : review.length ? 45 : waiting.length ? 0 : (summary.completed ? 100 : 0);
      $('pipeline-fill').style.width = `${progress}%`;
      $('pipeline-percent').textContent = `${progress}%`;
      $('pipeline-label').textContent = active.length
        ? `${active.length} ${active.length === 1 ? 'episode' : 'episodes'} processing`
        : review.length ? `${review.length} ${review.length === 1 ? 'episode needs' : 'episodes need'} trim review`
        : waiting.length ? `${waiting.length} waiting for the watcher` : 'Pipeline is idle';
    }

    function renderOutputs(outputs) {
      $('output-count').textContent = `${outputs.length} ${outputs.length === 1 ? 'folder' : 'folders'}`;
      $('output-list').innerHTML = outputs.length ? outputs.map((output) => `<div class="output-row">
        <div class="output-icon">${icons.folder}</div>
        <div><div class="output-name" title="${escapeHtml(output.name)}">${escapeHtml(output.name)}</div><div class="output-meta">Updated ${relativeTime(output.updated)}</div></div>
        <span class="clip-count">${output.clips} ${output.clips === 1 ? 'clip' : 'clips'}</span>
      </div>`).join('') : emptyState('No output yet', 'Completed clip folders will appear here.');
    }

    async function refreshStatus(manual = false) {
      if (manual) $('refresh-button').classList.add('spinning');
      try {
        const response = await fetch('/api/status', {cache: 'no-store'});
        if (!response.ok) throw new Error(`Status request failed (${response.status})`);
        const data = await response.json();
        renderWatcher(data.watcher);
        renderReference(data.reference);
        $('metric-waiting').textContent = data.summary.waiting;
        $('metric-processing').textContent = data.summary.processing;
        $('metric-completed').textContent = data.summary.completed;
        $('metric-clips').textContent = data.summary.clips;
        renderJobs(data.jobs, data.summary);
        renderOutputs(data.outputs);
        $('log-box').textContent = data.log.length ? data.log.join('\n') : 'No watcher messages yet.';
        await loadFacebook(manual);
      } catch (error) {
        renderWatcher({state: 'stopped', label: 'Dashboard offline', detail: error.message});
        if (manual) toast(error.message, 'error');
      } finally {
        $('refresh-button').classList.remove('spinning');
      }
    }

    function filterVideos(files) {
      return Array.from(files)
        .filter((file) => videoExtensions.has((file.name.split('.').pop() || '').toLowerCase()))
        .sort((left, right) => left.name.localeCompare(right.name, undefined, {numeric: true, sensitivity: 'base'}));
    }

    function uploadFiles(files) {
      const videos = filterVideos(files);
      if (!videos.length) {
        toast('No supported video files were selected.', 'error');
        return;
      }
      if (uploadInProgress) {
        toast('An upload is already in progress.', 'error');
        return;
      }

      uploadInProgress = true;
      const settings = currentSettings();
      if (settings.bulk_naming && !settings.series_name) {
        uploadInProgress = false;
        toast('Enter a series name before using bulk naming.', 'error');
        $('series-name').focus();
        return;
      }
      const form = new FormData();
      videos.forEach((file) => form.append('files', file, file.name));
      Object.entries(settings).forEach(([key, value]) => form.append(key, String(value)));
      $('upload-progress').classList.add('visible');
      $('upload-label').textContent = `Uploading ${videos.length} ${videos.length === 1 ? 'episode' : 'episodes'}…`;
      $('upload-percent').textContent = '0%';
      $('upload-fill').style.width = '0%';

      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/api/upload');
      xhr.upload.onprogress = (event) => {
        if (!event.lengthComputable) return;
        const percent = Math.round(event.loaded / event.total * 100);
        $('upload-percent').textContent = `${percent}%`;
        $('upload-fill').style.width = `${percent}%`;
      };
      xhr.onload = () => {
        uploadInProgress = false;
        try {
          const payload = JSON.parse(xhr.responseText || '{}');
          if (xhr.status < 200 || xhr.status >= 300) throw new Error(payload.error || 'Upload failed.');
          const added = payload.added?.length || 0;
          const failed = payload.errors?.length || 0;
          $('upload-percent').textContent = '100%';
          $('upload-fill').style.width = '100%';
          $('upload-label').textContent = `${added} ${added === 1 ? 'episode' : 'episodes'} added to the queue`;
          toast(`${added} ${added === 1 ? 'episode' : 'episodes'} uploaded${failed ? `, ${failed} skipped` : ''}.`, failed ? 'error' : 'success');
          if (settings.bulk_naming && added > 0) {
            $('starting-episode').value = settings.starting_episode + added;
            renderNamingPreview();
            saveSettings(false);
          }
          refreshStatus();
          setTimeout(() => $('upload-progress').classList.remove('visible'), 3800);
        } catch (error) {
          $('upload-label').textContent = 'Upload failed';
          toast(error.message, 'error');
        }
      };
      xhr.onerror = () => {
        uploadInProgress = false;
        $('upload-label').textContent = 'Upload connection failed';
        toast('The upload connection failed.', 'error');
      };
      xhr.send(form);
    }

    $('file-button').addEventListener('click', () => $('file-input').click());
    $('folder-button').addEventListener('click', () => $('folder-input').click());
    $('file-input').addEventListener('change', (event) => {
      uploadFiles(event.target.files);
      event.target.value = '';
    });
    $('folder-input').addEventListener('change', (event) => {
      uploadFiles(event.target.files);
      event.target.value = '';
    });
    $('refresh-button').addEventListener('click', () => refreshStatus(true));
    $('reference-button').addEventListener('click', () => $('reference-input').click());
    $('reference-input').addEventListener('change', (event) => uploadThemeReference(event.target.files[0]));
    $('profile-select').addEventListener('change', (event) => {
      captureProfileEditor();
      selectedProfileId = event.target.value;
      renderProfileEditor();
    });
    $('profile-new').addEventListener('click', () => {
      captureProfileEditor();
      const profile = blankProfile();
      profiles.push(profile);
      selectedProfileId = profile.id;
      renderProfileSelect();
      renderProfileEditor();
    });
    $('profile-delete').addEventListener('click', () => {
      profiles = profiles.filter((profile) => profile.id !== selectedProfileId);
      selectedProfileId = profiles[0]?.id || '';
      renderProfileSelect();
      renderProfileEditor();
    });
    $('profile-save').addEventListener('click', saveProfiles);
    $('profile-opening-mode').addEventListener('change', updateProfileModeControls);
    $('profile-credits-mode').addEventListener('change', updateProfileModeControls);
    $('override-add').addEventListener('click', () => {
      const profile = selectedProfile();
      if (!profile) return;
      captureProfileEditor();
      profile.episode_overrides.push({
        episode_match: '',
        opening: {mode: 'inherit', start: null, end: null},
        credits: {mode: 'inherit', start: null, final_duration: null}
      });
      renderProfileEditor();
    });
    $('override-list').addEventListener('change', updateProfileModeControls);
    $('override-list').addEventListener('click', (event) => {
      const button = event.target.closest('.override-remove');
      if (button) {
        button.closest('.override-row').remove();
        updateProfileModeControls();
      }
    });
    $('job-list').addEventListener('click', (event) => {
      const button = event.target.closest('.review-approve');
      if (button) approveTrim(button.closest('.review-panel'));
    });
    $('facebook-connect').addEventListener('click', async () => {
      const token = $('facebook-token').value.trim();
      if (!token) { toast('Paste a Facebook Page Access Token first.', 'error'); return; }
      $('facebook-connect').disabled = true;
      try {
        await facebookRequest('/api/facebook/connect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token, page_id: $('facebook-page-id').value.trim()})});
        $('facebook-token').value = '';
        toast('Facebook Page connected.', 'success');
      } catch (error) {
        toast(error.message, 'error');
      } finally {
        $('facebook-connect').disabled = false;
      }
    });
    $('facebook-test').addEventListener('click', async () => {
      try { await facebookRequest('/api/facebook/test', {method: 'POST'}); toast('Facebook connection is valid.', 'success'); }
      catch (error) { toast(error.message, 'error'); }
    });
    $('facebook-disconnect').addEventListener('click', async () => {
      try { await facebookRequest('/api/facebook/disconnect', {method: 'POST'}); toast('Facebook disconnected.', 'success'); }
      catch (error) { toast(error.message, 'error'); }
    });
    $('facebook-auto').addEventListener('change', () => saveFacebookSettings());
    $('facebook-mode').addEventListener('change', async () => {
      try { await facebookRequest('/api/facebook/mode', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify({mode:$('facebook-mode').value})}); }
      catch (error) { toast(error.message,'error'); loadFacebook(); }
    });
    $('facebook-save-caption').addEventListener('click',async () => { try { await facebookRequest('/api/facebook/caption',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({template:$('facebook-caption').value})}); toast('Caption saved.','success'); } catch(error) { toast(error.message,'error'); } });
    $('facebook-select-all').addEventListener('click',() => $('facebook-queue').querySelectorAll('.facebook-select').forEach((box) => { box.checked=true; }));
    ['approve','pause','resume','skip','remove'].forEach((action) => $('facebook-bulk-'+action).addEventListener('click',async () => {
      const ids=[...$('facebook-queue').querySelectorAll('.facebook-select:checked')].map((box) => Number(box.closest('[data-clip-id]').dataset.clipId));
      try { await facebookRequest('/api/facebook/bulk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids,action})}); toast('Queue updated.','success'); } catch(error) { toast(error.message,'error'); }
    }));
    $('facebook-queue-authorized').addEventListener('click',async () => { try { await facebookRequest('/api/facebook/queue-authorized',{method:'POST'}); } catch(error) { toast(error.message,'error'); } });
    ['facebook-source-filter','facebook-state-filter'].forEach((id) => $(id).addEventListener('change', () => { if (facebookData) renderFacebook(facebookData); }));
    $('facebook-frequency').addEventListener('change', () => saveFacebookSettings());
    $('facebook-reel-limit').addEventListener('change', () => saveFacebookSettings());
    $('facebook-pause').addEventListener('click', () => saveFacebookSettings({paused: !facebookData?.settings?.paused}));
    $('facebook-automation').addEventListener('click',async () => { try { await facebookRequest('/api/facebook/automation',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:!facebookData?.settings?.automation_paused})}); } catch(error) { toast(error.message,'error'); } });
    $('facebook-refresh').addEventListener('click', () => loadFacebook(true));
    $('facebook-queue').addEventListener('click', (event) => {
      const item = event.target.closest('.facebook-item');
      if (!item) return;
      const clipId = Number.parseInt(item.dataset.clipId, 10);
      if (event.target.closest('.facebook-approve')) {
        const confirmed = Boolean(item.querySelector('.facebook-rights')?.checked);
        facebookClipAction(clipId, 'approve', {rights_confirmed: confirmed});
      } else if (event.target.closest('.facebook-retry')) {
        facebookClipAction(clipId, 'retry');
      } else if (event.target.closest('.facebook-resume-upload')) {
        facebookClipAction(clipId, 'resume-upload');
      } else if (event.target.closest('.facebook-check-session')) {
        fetch(`/api/facebook/clips/${clipId}/session`, {headers: {'X-Cartoon-Clipper': 'dashboard'}, cache: 'no-store'})
          .then(async (response) => { const data = await response.json(); if (!response.ok) throw new Error(data.error); toast(`Meta upload: ${data.uploading || 'unknown'}; processing: ${data.processing || 'unknown'}; publishing: ${data.publishing || 'unknown'}.`, 'success'); })
          .catch((error) => toast(error.message, 'error'));
      } else if (event.target.closest('.facebook-auth-details')) {
        const clip=facebookData?.queue.find((row) => row.id===clipId), source=clip?.authorization_details;
        if (source) alert(`Source: ${source.name}\nRights: ${source.rights_basis}\nReference: ${source.reference}\nAuthorized by: ${source.authorized_by}\nDate: ${source.authorized_date}\nExpires: ${source.expires || 'No expiration'}`);
      } else if (event.target.closest('.facebook-publish-now')) {
        facebookClipAction(clipId, 'publish-now');
      } else if (event.target.closest('.facebook-up')) {
        reorderFacebook(clipId, -1);
      } else if (event.target.closest('.facebook-down')) {
        reorderFacebook(clipId, 1);
      }
    });
    ['exclude-theme', 'exclude-credits', 'clip-length', 'vertical-render', 'output-width', 'output-height', 'bulk-naming', 'series-name', 'season-number', 'starting-episode']
      .forEach((id) => $(id).addEventListener('input', queueSettingsSave));

    const dropZone = $('drop-zone');
    ['dragenter', 'dragover'].forEach((name) => dropZone.addEventListener(name, (event) => {
      event.preventDefault();
      dropZone.classList.add('dragging');
    }));
    ['dragleave', 'drop'].forEach((name) => dropZone.addEventListener(name, (event) => {
      event.preventDefault();
      dropZone.classList.remove('dragging');
    }));
    dropZone.addEventListener('drop', (event) => uploadFiles(event.dataTransfer.files));

    loadSettings();
    loadProfiles();
    let sourceRecords = [], editingSource = null;
    async function sourceRequest(path, method='GET', body=null) {
      const response = await fetch(path, {method, headers:{'X-Cartoon-Clipper':'dashboard','Content-Type':'application/json'}, ...(body === null ? {} : {body:JSON.stringify(body)})});
      const result = await response.json(); if (!response.ok) throw new Error(result.error || 'Source request failed.'); return result;
    }
    function clearSourceForm() {
      editingSource = null;
      ['source-name','source-path','source-reference','source-authorizer','source-expires','source-series','source-episodes','source-caption'].forEach((id) => { $(id).value=''; });
      $('source-date').value = new Date().toISOString().slice(0,10); $('source-priority').value='0'; $('source-recursive').checked=false; $('source-auto').checked=false; $('source-save').textContent='Add source';
    }
    async function loadSources() {
      try {
        sourceRecords = (await sourceRequest('/api/sources')).sources;
        const filter=$('facebook-source-filter'), selected=filter.value;
        filter.innerHTML = '<option value="">All sources</option>' + sourceRecords.map((s) => `<option value="${s.id}">${escapeHtml(s.name)}</option>`).join(''); filter.value=selected;
        $('sources-list').innerHTML = sourceRecords.length ? sourceRecords.map((s) => `<div class="facebook-item" data-source-id="${s.id}"><div class="facebook-item-name">${escapeHtml(s.name)}</div><div class="facebook-item-meta">${escapeHtml(s.rights_basis)} · ${escapeHtml(s.path)} · ${s.clips} clips · ${s.published} published · ${escapeHtml(s.status)} · Auto ${s.auto_publish ? 'on' : 'off'}${s.uncertain ? ' · Publication may already have been requested: review in Meta' : ''}</div><div class="facebook-item-actions">${s.revoked_at ? '' : '<button class="small-button source-edit" type="button">Edit</button><button class="small-button source-toggle" type="button">Enable / disable</button><button class="small-button source-auto-toggle" type="button">Toggle auto</button><button class="small-button source-revoke" type="button">Revoke</button><button class="small-button source-rescan" type="button">Rescan</button>'}<button class="small-button source-view" type="button">View clips / history</button></div></div>`).join('') : emptyState('No authorized sources','Add a source only after establishing distribution rights.');
      } catch(error) { toast(error.message,'error'); }
    }
    $('source-save').addEventListener('click', async () => {
      const data={name:$('source-name').value,scope:$('source-scope').value,path:$('source-path').value,rights_basis:$('source-rights').value,reference:$('source-reference').value,authorized_by:$('source-authorizer').value,authorized_date:$('source-date').value,expires:$('source-expires').value || null,series:$('source-series').value,episode_paths:$('source-episodes').value.split('\n').map((v)=>v.trim()).filter(Boolean),caption:$('source-caption').value,priority:Number.parseInt($('source-priority').value,10)||0,recursive:$('source-recursive').checked,auto_publish:$('source-auto').checked};
      try { await sourceRequest(editingSource ? `/api/sources/${editingSource}` : '/api/sources', editingSource ? 'PUT' : 'POST',data); clearSourceForm(); await loadSources(); await loadFacebook(); } catch(error) { toast(error.message,'error'); }
    });
    $('source-cancel').addEventListener('click',clearSourceForm);
    $('sources-list').addEventListener('click', async (event) => {
      const item=event.target.closest('[data-source-id]'); if (!item) return; const s=sourceRecords.find((row)=>row.id===Number(item.dataset.sourceId)); if (!s) return;
      try {
        if (event.target.closest('.source-edit')) { editingSource=s.id; $('source-save').textContent='Save source'; $('source-name').value=s.name; $('source-path').value=s.path; $('source-scope').value=s.scope; $('source-rights').value=s.rights_basis; $('source-reference').value=s.reference; $('source-authorizer').value=s.authorized_by; $('source-date').value=s.authorized_date; $('source-expires').value=s.expires || ''; $('source-series').value=s.series; $('source-episodes').value=JSON.parse(s.episode_paths).join('\n'); $('source-caption').value=s.caption; $('source-priority').value=s.priority; $('source-recursive').checked=Boolean(s.recursive); $('source-auto').checked=Boolean(s.auto_publish); }
        else if (event.target.closest('.source-toggle')) await sourceRequest(`/api/sources/${s.id}/controls`,'POST',{enabled:!s.enabled,auto_publish:Boolean(s.auto_publish)});
        else if (event.target.closest('.source-auto-toggle')) await sourceRequest(`/api/sources/${s.id}/controls`,'POST',{enabled:Boolean(s.enabled),auto_publish:!s.auto_publish});
        else if (event.target.closest('.source-revoke')) { if (!confirm('Revoke this source authorization? Unpublished clips will be held.')) return; await sourceRequest(`/api/sources/${s.id}/revoke`,'POST'); }
        else if (event.target.closest('.source-rescan')) await sourceRequest(`/api/sources/${s.id}/rescan`,'POST');
        else if (event.target.closest('.source-view')) { $('facebook-source-filter').value=String(s.id); if (facebookData) renderFacebook(facebookData); }
        await loadSources(); await loadFacebook();
      } catch(error) { toast(error.message,'error'); }
    });
    clearSourceForm(); loadSources();
    loadFacebook();
    refreshStatus();
    refreshTimer = setInterval(() => { if (!document.hidden) refreshStatus(); }, 2500);
  </script>
</body>
</html>
"""


def _safe_upload_name(raw_name: str) -> str:
    name = Path(raw_name.replace("\\", "/")).name.strip().rstrip(". ")
    name = "".join("_" if ord(char) < 32 or char in '<>:"/\\|?*' else char for char in name)
    if name in {"", ".", ".."}:
        raise ValueError("The file has no usable name.")
    if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError("Unsupported video format.")
    return name


def _available_destination(filename: str) -> Path:
    requested = INPUT / filename
    if not requested.exists() and not (PROCESSED / f"{filename}.done").exists():
        return requested
    stem = requested.stem
    suffix = requested.suffix
    counter = 2
    while True:
        candidate = INPUT / f"{stem} ({counter}){suffix}"
        if not candidate.exists() and not (PROCESSED / f"{candidate.name}.done").exists():
            return candidate
        counter += 1


def _settings_from_form() -> dict[str, object]:
    defaults = _load_settings()
    return _normalize_settings(
        {
            key: request.form.get(key, defaults[key])
            for key in DEFAULT_SETTINGS
        }
    )


def _bulk_filename(original: str, settings: dict[str, object], episode_number: int) -> str:
    suffix = Path(original).suffix.lower()
    season = int(settings["season_number"])
    series = str(settings["series_name"])
    return _safe_upload_name(f"{series} - S{season:02d}E{episode_number:02d}{suffix}")


def _job_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value).replace("\r", " ").replace("\n", " ")


def _effective_trim_options(filename: str, settings: dict[str, object]) -> dict[str, object]:
    matched = resolve_profile(_load_profiles(), filename)
    if matched is not None:
        return matched
    return {
        "profile_id": "",
        "profile_name": "",
        "series_match": "",
        "episode_override": "",
        "opening_mode": "automatic" if settings["exclude_theme"] else "disabled",
        "opening_start": None,
        "opening_end": None,
        "credits_mode": "automatic" if settings["exclude_credits"] else "disabled",
        "credits_start": None,
        "credits_final_duration": None,
    }


def _write_job_options(filename: str, settings: dict[str, object]) -> Path:
    path = STATUS / f"{filename}.job"
    trim = _effective_trim_options(filename, settings)
    _atomic_text(
        path,
        "\n".join(
            (
                f"exclude_theme={1 if settings['exclude_theme'] else 0}",
                f"exclude_credits={1 if settings['exclude_credits'] else 0}",
                f"clip_length={settings['clip_length']}",
                f"vertical_render={1 if settings['vertical_render'] else 0}",
                f"output_width={settings['output_width']}",
                f"output_height={settings['output_height']}",
                f"profile_id={_job_value(trim['profile_id'])}",
                f"profile_name={_job_value(trim['profile_name'])}",
                f"episode_override={_job_value(trim['episode_override'])}",
                f"opening_mode={_job_value(trim['opening_mode'])}",
                f"opening_start={_job_value(trim['opening_start'])}",
                f"opening_end={_job_value(trim['opening_end'])}",
                f"credits_mode={_job_value(trim['credits_mode'])}",
                f"credits_start={_job_value(trim['credits_start'])}",
                f"credits_final_duration={_job_value(trim['credits_final_duration'])}",
                "",
            )
        ),
    )
    return path


def _reference_status() -> dict[str, object]:
    try:
        reference_stat = THEME_REFERENCE.stat()
        return {
            "installed": reference_stat.st_size > 44,
            "size": reference_stat.st_size,
            "updated": int(reference_stat.st_mtime),
        }
    except OSError:
        return {"installed": False, "size": 0, "updated": 0}


def _read_status(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            key, separator, value = line.partition("=")
            if separator and key:
                values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def _tail(path: Path, limit: int = 18) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            remaining = handle.tell()
            block = 4096
            data = b""
            while remaining > 0 and data.count(b"\n") <= limit:
                size = min(block, remaining)
                remaining -= size
                handle.seek(remaining)
                data = handle.read(size) + data
        return data.decode("utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []


def _watcher_status(now: float) -> dict[str, object]:
    try:
        age = max(0, now - HEARTBEAT.stat().st_mtime)
    except OSError:
        return {
            "state": "stopped",
            "label": "Watcher offline",
            "detail": "No heartbeat. Restart the Cartoon Clipper container or Scripts/start-watcher.sh.",
        }
    if age <= 35:
        return {
            "state": "running",
            "label": "Watcher running",
            "detail": f"Last heartbeat {int(age)} seconds ago.",
        }
    return {
        "state": "stopped",
        "label": "Watcher offline",
        "detail": f"Last heartbeat was {int(age)} seconds ago.",
    }


def _output_rows() -> tuple[list[dict[str, object]], int]:
    rows: list[dict[str, object]] = []
    total_clips = 0
    try:
        directories = [
            path for path in OUTPUT.iterdir()
            if path.is_dir() and path.name not in {"Queue", "Published", "Failed"}
        ]
    except OSError:
        directories = []
    for directory in directories:
        try:
            clips = sum(1 for path in directory.iterdir() if path.is_file() and path.suffix.lower() == ".mp4")
            updated = directory.stat().st_mtime
        except OSError:
            continue
        total_clips += clips
        rows.append({"name": directory.name, "clips": clips, "updated": int(updated)})
    rows.sort(key=lambda item: int(item["updated"]), reverse=True)
    return rows[:12], total_clips


def _jobs() -> list[dict[str, object]]:
    jobs_by_name: dict[str, dict[str, object]] = {}
    try:
        input_files = [
            path for path in INPUT.iterdir()
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
        ]
    except OSError:
        input_files = []

    for source in input_files:
        marker = PROCESSED / f"{source.name}.done"
        status_path = STATUS / f"{source.name}.status"
        status = _read_status(status_path)
        state = status.get("state", "queued")
        if marker.exists():
            state = "completed"
        if state not in {"queued", "processing", "review", "completed", "failed"}:
            state = "queued"
        try:
            source_stat = source.stat()
            size = source_stat.st_size
            updated = int(status.get("updated", 0) or source_stat.st_mtime)
        except (OSError, ValueError):
            size = 0
            updated = int(time.time())
        try:
            progress = max(0, min(100, int(float(status.get("progress", "0")))))
        except ValueError:
            progress = 0
        if state == "completed":
            progress = 100
        elif state == "queued" and progress == 0:
            progress = 2
        jobs_by_name[source.name] = {
            "name": source.name,
            "state": state,
            "stage": status.get("stage") or ("Completed" if state == "completed" else "Waiting for watcher"),
            "progress": progress,
            "size": size,
            "updated": updated,
            "message": status.get("message", ""),
            "review": {
                "opening_start": status.get("suggested_opening_start", ""),
                "opening_end": status.get("suggested_opening_end", ""),
                "credits_start": status.get("suggested_credits_start", ""),
                "reason": status.get("review_reason", ""),
            },
        }

    try:
        markers = list(PROCESSED.glob("*.done"))
    except OSError:
        markers = []
    for marker in markers:
        name = marker.name.removesuffix(".done")
        if name in jobs_by_name:
            continue
        status = _read_status(STATUS / f"{name}.status")
        try:
            updated = int(status.get("updated", 0) or marker.stat().st_mtime)
        except (OSError, ValueError):
            updated = int(time.time())
        jobs_by_name[name] = {
            "name": name,
            "state": "completed",
            "stage": status.get("stage", "Completed"),
            "progress": 100,
            "size": 0,
            "updated": updated,
        }

    rank = {"review": 0, "processing": 1, "failed": 2, "queued": 3, "completed": 4}
    return sorted(
        jobs_by_name.values(),
        key=lambda item: (rank.get(str(item["state"]), 9), -int(item["updated"])),
    )[:100]


@app.get("/")
def index():
    return PAGE


@app.get("/api/status")
def api_status():
    now = time.time()
    jobs = _jobs()
    outputs, total_clips = _output_rows()
    summary = {
        "waiting": sum(1 for job in jobs if job["state"] == "queued"),
        "processing": sum(1 for job in jobs if job["state"] == "processing"),
        "review": sum(1 for job in jobs if job["state"] == "review"),
        "completed": sum(1 for job in jobs if job["state"] == "completed"),
        "failed": sum(1 for job in jobs if job["state"] == "failed"),
        "outputs": len(outputs),
        "clips": total_clips,
    }
    return jsonify(
        generated_at=int(now),
        watcher=_watcher_status(now),
        reference=_reference_status(),
        summary=summary,
        jobs=jobs,
        outputs=outputs,
        log=_tail(WATCHER_LOG),
    )


@app.get("/api/settings")
def api_get_settings():
    return jsonify(_load_settings())


@app.put("/api/settings")
def api_put_settings():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A JSON settings object is required."), 400
    return jsonify(_save_settings(payload))


@app.get("/api/profiles")
def api_get_profiles():
    return jsonify(_load_profiles())


@app.put("/api/profiles")
def api_put_profiles():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="A JSON profile collection is required."), 400
    try:
        profiles = _save_profiles(payload)
    except (OSError, ValueError) as error:
        return jsonify(error=str(error)), 400
    return jsonify(profiles)


@app.before_request
def protect_facebook_controls():
    if not (request.path.startswith('/api/facebook') or request.path.startswith('/api/sources')):
        return None
    # A forwarded HTTPS header is trusted only from an explicitly configured
    # reverse proxy. Direct LAN clients cannot impersonate that proxy.
    remote = request.environ.get('cartoon_clipper.original_peer', '')
    try:
        local = ipaddress.ip_address(remote).is_loopback
    except ValueError:
        local = False
    if not local and not request.environ.get('cartoon_clipper.trusted_proxy_https', False):
        return jsonify(error='Use the authenticated HTTPS dashboard through a configured trusted proxy.'), 403
    if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        # A cross-site form cannot set this header; no CORS access is granted.
        if request.headers.get('X-Cartoon-Clipper') != 'dashboard':
            return jsonify(error='Use the dashboard to change Facebook publishing controls.'), 403
        origin = request.headers.get('Origin')
        if origin and origin.rstrip('/') != request.host_url.rstrip('/'):
            return jsonify(error='Cross-site publishing requests are blocked.'), 403
    if request.path == '/api/facebook/connect':
        if not local and not request.environ.get('cartoon_clipper.trusted_proxy_https', False):
            return jsonify(error='Use an authenticated HTTPS dashboard connection before entering a Page token.'), 403
        if not request.is_json or (request.content_length or 0) > 16384:
            return jsonify(error='Send a JSON Page-token request smaller than 16 KB.'), 400
    return None


@app.after_request
def private_facebook_responses(response):
    if request.path.startswith('/api/facebook') or request.path.startswith('/api/sources'):
        response.headers['Cache-Control'] = 'no-store'
    return response


def _facebook_api_error(error: Exception):
    payload = request.get_json(silent=True)
    supplied = str(payload.get('token', '')) if isinstance(payload, dict) else ''
    message = _safe_error(error, supplied)
    try:
        message = _safe_error(message, FACEBOOK.vault.load() or '')
    except (AttributeError, OSError, RuntimeError, ValueError):
        pass
    if isinstance(error, KeyError):
        return jsonify(error=message.strip("'")), 404
    if isinstance(error, GraphAPIError):
        status = 401 if error.authorization_error else 503 if error.retryable else 400
        return jsonify(error=message), status
    return jsonify(error=message), 400


@app.get("/api/facebook")
def api_facebook_status():
    return jsonify(FACEBOOK.public_status())


@app.put('/api/facebook/mode')
def api_facebook_mode():
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify(FACEBOOK.set_publishing_mode(payload.get('mode', '')))
    except (ValueError, RuntimeError, OSError) as error:
        return _facebook_api_error(error)


@app.put('/api/facebook/automation')
def api_facebook_automation():
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify(FACEBOOK.set_automation_paused(payload.get('paused')))
    except (TypeError, ValueError, RuntimeError, OSError) as error:
        return _facebook_api_error(error)


@app.put('/api/facebook/caption')
def api_facebook_caption():
    payload = request.get_json(silent=True) or {}
    try:
        template = payload.get('template')
        if not isinstance(template, str):
            raise ValueError('Caption must be text.')
        return jsonify(FACEBOOK.set_caption(template))
    except (ValueError, RuntimeError, OSError) as error:
        return _facebook_api_error(error)


@app.post('/api/facebook/bulk')
def api_facebook_bulk():
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify(FACEBOOK.bulk_action(payload.get('ids', []), payload.get('action', '')))
    except (TypeError, ValueError, RuntimeError, OSError) as error:
        return _facebook_api_error(error)


@app.post('/api/facebook/queue-authorized')
def api_facebook_queue_authorized():
    try:
        FACEBOOK.queue_authorized()
        return jsonify(FACEBOOK.public_status())
    except (ValueError, RuntimeError, OSError) as error:
        return _facebook_api_error(error)


@app.get('/api/sources')
def api_sources_list():
    records = FACEBOOK.source_auth.list()
    with FACEBOOK._db() as db:
        for source in records:
            source['clips'] = db.execute('SELECT COUNT(*) FROM publishing_clips WHERE authorization_id=?', (source['id'],)).fetchone()[0]
            source['published'] = db.execute("SELECT COUNT(*) FROM publishing_clips WHERE authorization_id=? AND state='published'", (source['id'],)).fetchone()[0]
            source['uncertain'] = db.execute("SELECT COUNT(*) FROM publishing_clips WHERE authorization_id=? AND (state='publishing' OR (state IN ('failed','retry_wait') AND resume_state='publishing'))", (source['id'],)).fetchone()[0]
            today = datetime.date.today().isoformat()
            source['status'] = ('Revoked' if source['revoked_at'] else 'Disabled' if not source['enabled'] else 'Not active yet' if source['authorized_date'] > today else 'Expired' if source['expires'] and source['expires'] < today else 'Authorized')
    return jsonify(sources=records)


def _source_values(payload):
    if not isinstance(payload, dict):
        raise ValueError('Source details are required.')
    keys = {'name','scope','path','rights_basis','reference','authorized_by','authorized_date','expires','recursive','auto_publish','series','episode_paths','caption','priority'}
    if set(payload) - keys:
        raise ValueError('Unknown source field.')
    return payload


@app.post('/api/sources')
def api_sources_create():
    try:
        values = _source_values(request.get_json(silent=True))
        return jsonify(id=FACEBOOK.source_auth.create(**values)), 201
    except (TypeError, ValueError, OSError) as error:
        return _facebook_api_error(error)


@app.put('/api/sources/<int:ident>')
def api_sources_update(ident: int):
    try:
        values = _source_values(request.get_json(silent=True))
        with FACEBOOK.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired:
                raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            FACEBOOK.source_auth.update(ident, **values)
        return jsonify(ok=True)
    except (TypeError, ValueError, OSError, RuntimeError) as error:
        return _facebook_api_error(error)


@app.post('/api/sources/<int:ident>/controls')
def api_sources_controls(ident: int):
    payload = request.get_json(silent=True) or {}
    try:
        FACEBOOK.change_source(ident, enabled=payload.get('enabled'), auto_publish=payload.get('auto_publish'))
        return jsonify(ok=True)
    except (TypeError, ValueError, OSError, RuntimeError) as error:
        return _facebook_api_error(error)


@app.post('/api/sources/<int:ident>/revoke')
def api_sources_revoke(ident: int):
    try:
        FACEBOOK.change_source(ident, revoke=True)
        return jsonify(ok=True)
    except (KeyError, ValueError, OSError, RuntimeError) as error:
        return _facebook_api_error(error)


@app.post('/api/sources/<int:ident>/rescan')
def api_sources_rescan(ident: int):
    try:
        if not any(row['id'] == ident and not row['revoked_at'] for row in FACEBOOK.source_auth.list()):
            raise ValueError('Source is missing or revoked.')
        FACEBOOK.discover()
        with FACEBOOK._db() as db:
            db.execute("UPDATE source_authorizations SET last_scanned=datetime('now') WHERE id=?", (ident,))
        return jsonify(ok=True)
    except (ValueError, RuntimeError, OSError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/connect")
def api_facebook_connect():
    payload = request.get_json(silent=True)
    token = payload.get("token", "") if isinstance(payload, dict) else ""
    page_id = payload.get("page_id", "") if isinstance(payload, dict) else ""
    try:
        return jsonify(FACEBOOK.connect(str(token), str(page_id)))
    except (GraphAPIError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/test")
def api_facebook_test():
    try:
        return jsonify(FACEBOOK.test_connection())
    except (GraphAPIError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/disconnect")
def api_facebook_disconnect():
    try:
        return jsonify(FACEBOOK.disconnect())
    except (OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.put("/api/facebook/settings")
def api_facebook_settings():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Facebook publishing settings are required."), 400
    try:
        return jsonify(
            FACEBOOK.update_settings(
                auto_enabled=payload.get("auto_enabled", False),
                paused=payload.get("paused", False),
                frequency_seconds=payload.get("frequency_seconds", 3600),
                reel_max_seconds=payload.get("reel_max_seconds"),
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/clips/<int:clip_id>/approve")
def api_facebook_approve(clip_id: int):
    payload = request.get_json(silent=True)
    confirmed = payload.get("rights_confirmed") is True if isinstance(payload, dict) else False
    try:
        return jsonify(FACEBOOK.approve(clip_id, rights_confirmed=confirmed))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/clips/<int:clip_id>/publish-now")
def api_facebook_publish_now(clip_id: int):
    try:
        return jsonify(FACEBOOK.publish_now(clip_id))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/clips/<int:clip_id>/retry")
def api_facebook_retry(clip_id: int):
    try:
        return jsonify(FACEBOOK.retry(clip_id))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/clips/<int:clip_id>/resume-upload")
def api_facebook_resume_upload(clip_id: int):
    try:
        return jsonify(FACEBOOK.resume_uploaded(clip_id))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.get("/api/facebook/clips/<int:clip_id>/session")
def api_facebook_check_session(clip_id: int):
    try:
        return jsonify(FACEBOOK.check_session(clip_id))
    except (GraphAPIError, KeyError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/facebook/reorder")
def api_facebook_reorder():
    payload = request.get_json(silent=True)
    clip_ids = payload.get("clip_ids", []) if isinstance(payload, dict) else []
    if not isinstance(clip_ids, list) or any(not isinstance(value, int) for value in clip_ids):
        return jsonify(error="A list of queued clip IDs is required."), 400
    try:
        return jsonify(FACEBOOK.reorder(clip_ids))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        return _facebook_api_error(error)


@app.post("/api/jobs/<path:filename>/trim-review")
def api_trim_review(filename: str):
    try:
        safe_name = _safe_upload_name(filename)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    if safe_name != filename:
        return jsonify(error="Invalid episode filename."), 400
    source = INPUT / safe_name
    if not source.is_file():
        return jsonify(error="The source episode is no longer in the input queue."), 404
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Review timing values are required."), 400

    status_path = STATUS / f"{safe_name}.status"
    status = _read_status(status_path)

    def review_number(key: str) -> float | None:
        value = payload.get(key, status.get(f"suggested_{key}", ""))
        if value in {None, ""}:
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError) as error:
            raise ValueError(f"{key.replace('_', ' ').title()} must be a number.") from error
        if parsed < 0:
            raise ValueError(f"{key.replace('_', ' ').title()} cannot be negative.")
        return round(parsed, 3)

    try:
        opening_start = review_number("opening_start")
        opening_end = review_number("opening_end")
        credits_start = review_number("credits_start")
    except ValueError as error:
        return jsonify(error=str(error)), 400
    if (opening_start is None) != (opening_end is None):
        return jsonify(error="Opening start and end must be reviewed together."), 400
    if opening_start is not None and opening_end <= opening_start:
        return jsonify(error="Opening end must be later than opening start."), 400
    if opening_start is None and credits_start is None:
        return jsonify(error="No suggested trim timing is available to approve."), 400

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            probe = subprocess.run(
                [
                    ffprobe,
                    "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(source),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            duration = float(probe.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return jsonify(error=f"Could not validate the episode duration: {error}"), 400
        if opening_end is not None and opening_end >= duration:
            return jsonify(error="Opening trim must end before the episode ends."), 400
        if credits_start is not None and not 0 < credits_start <= duration:
            return jsonify(error="Credits start must fall inside the episode."), 400
        if opening_end is not None and credits_start is not None and opening_end >= credits_start:
            return jsonify(error="Opening trim must end before the credits start."), 400

    job_path = STATUS / f"{safe_name}.job"
    options = _read_status(job_path)
    if opening_start is not None and opening_end is not None:
        options.update(
            opening_mode="manual",
            opening_start=_job_value(opening_start),
            opening_end=_job_value(opening_end),
        )
    if credits_start is not None:
        options.update(
            credits_mode="manual_start",
            credits_start=_job_value(credits_start),
            credits_final_duration="",
        )
    options["review_approved"] = "1"
    _atomic_text(job_path, "".join(f"{key}={value}\n" for key, value in options.items()))
    _atomic_text(
        status_path,
        "\n".join(
            (
                "state=queued",
                "stage=Approved trim waiting for watcher",
                "progress=2",
                f"updated={int(time.time())}",
                "message=Reviewed timing approved; automatic detection will not be repeated.",
                "",
            )
        ),
    )
    return jsonify(ok=True, filename=safe_name)


@app.post("/api/theme-reference")
def api_theme_reference():
    upload = request.files.get("reference")
    if upload is None or not upload.filename:
        return jsonify(error="Select a WAV reference file."), 400
    if Path(upload.filename).suffix.lower() != ".wav":
        return jsonify(error="The theme reference must be a WAV file."), 400

    temporary = BASE / f".theme-reference.{uuid.uuid4().hex}.uploading"
    normalized = BASE / f".theme-reference.{uuid.uuid4().hex}.wav"
    try:
        upload.save(temporary)
        size = temporary.stat().st_size
        if size <= 44:
            raise ValueError("The WAV reference file is empty or invalid.")
        if size > 500 * 1024**2:
            raise ValueError("The WAV reference file must be smaller than 500 MB.")
        with temporary.open("rb") as handle:
            header = handle.read(12)
        if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE":
            raise ValueError("The selected file is not a valid RIFF/WAVE file.")

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(temporary), "-vn", "-ac", "1", "-ar", "16000",
                    "-c:a", "pcm_s16le", str(normalized),
                ],
                check=True,
                capture_output=True,
                timeout=180,
            )
        else:
            with wave.open(str(temporary), "rb") as handle:
                compatible = (
                    handle.getnchannels() == 1
                    and handle.getframerate() == 16000
                    and handle.getsampwidth() == 2
                )
            if not compatible:
                raise ValueError("FFmpeg is required to normalize this WAV reference.")
            temporary.replace(normalized)

        normalized.replace(THEME_REFERENCE)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return jsonify(error=str(error)), 400
    finally:
        temporary.unlink(missing_ok=True)
        normalized.unlink(missing_ok=True)
    return jsonify(reference=_reference_status()), 201


@app.get("/api/health")
def api_health():
    watcher_state = _watcher_status(time.time())["state"]
    return jsonify(ok=watcher_state == "running", watcher=watcher_state), (200 if watcher_state == "running" else 503)


@app.post("/api/upload")
def api_upload():
    uploads = request.files.getlist("files")
    if not uploads:
        return jsonify(error="No files were included in the upload."), 400

    settings = _settings_from_form()
    if settings["bulk_naming"] and not settings["series_name"]:
        return jsonify(error="A series name is required when bulk naming is enabled."), 400

    added: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    for upload in uploads:
        raw_name = upload.filename or ""
        job_path: Path | None = None
        try:
            filename = _safe_upload_name(raw_name)
            if settings["bulk_naming"]:
                episode_number = int(settings["starting_episode"]) + len(added)
                filename = _bulk_filename(filename, settings, episode_number)
            temporary = INPUT / f".{uuid.uuid4().hex}.uploading"
            try:
                upload.save(temporary)
                if temporary.stat().st_size <= 0:
                    raise ValueError("The uploaded file was empty.")
                with UPLOAD_LOCK:
                    destination = _available_destination(filename)
                    job_path = _write_job_options(destination.name, settings)
                    try:
                        temporary.replace(destination)
                    except OSError:
                        job_path.unlink(missing_ok=True)
                        raise
            finally:
                temporary.unlink(missing_ok=True)
            added.append({"name": destination.name, "size": destination.stat().st_size})
        except (OSError, ValueError) as error:
            if job_path is not None:
                job_path.unlink(missing_ok=True)
            errors.append({"name": raw_name or "Unnamed file", "error": str(error)})

    status = 201 if added else 400
    return jsonify(added=added, errors=errors), status


@app.errorhandler(413)
def upload_too_large(_error):
    return jsonify(error="The upload exceeds the configured maximum size."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "1124")), threaded=True)
