from __future__ import annotations

import hashlib
from contextlib import contextmanager
import http.client
import json
import math
import os
import re
import secrets
import shutil
import string
import datetime
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken
from UI.source_authorization import SourceAuthorizations
from UI.provenance import verify as verify_provenance


GRAPH_API_VERSION = os.environ.get("CARTOON_CLIPPER_META_API_VERSION", "v26.0")
FREQUENCIES = {900, 1800, 3600, 7200, 10800, 14400, 21600, 43200, 86400}
DOCUMENTED_REEL_SECONDS = 60.0
MAX_REEL_SECONDS = 90.0
MIN_REEL_SECONDS = 4.0
ACTIVE_STATES = {
    "starting",
    "preparing",
    "ready",
    "initialized",
    "uploading",
    "uploaded",
    "publishing",
}
WAITING_STATES = ACTIVE_STATES | {"queued", "retry_wait"}
AUTH_ERROR_CODES = {190, 102, 104, 10, 200}
RATE_LIMIT_CODES = {4, 17, 32, 613}


class ClosingSQLiteConnection(sqlite3.Connection):
    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()


def _atomic_bytes(path: Path, contents: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    with temporary.open("wb") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, mode)
    os.replace(temporary, path)
    os.chmod(path, mode)


def _safe_error(message: object, token: str = "") -> str:
    text = re.sub(r"[\x00-\x1f]+", " ", str(message or "Unknown Meta API error")).strip()
    if token:
        text = text.replace(token, "[redacted]")
    text = re.sub(r"(?i)((?:access|input)[_ -]?token[=:\s]+)[^\s&,]+", r"\1[redacted]", text)
    return text[:600]


class GraphAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        code: int = 0,
        subcode: int = 0,
        transient: bool = False,
        retry_after: int = 0,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.subcode = subcode
        self.transient = transient
        self.retry_after = retry_after

    @property
    def authorization_error(self) -> bool:
        return self.code in AUTH_ERROR_CODES or self.status in {401, 403}

    @property
    def retryable(self) -> bool:
        return self.transient or self.status in {408, 429, 500, 502, 503, 504} or self.code in RATE_LIMIT_CODES


class TokenVault:
    """Encrypted Page-token storage kept under /data/Config, never under web assets."""

    def __init__(self, config_dir: Path) -> None:
        self.key_path = config_dir / ".facebook-token.key"
        self.token_path = config_dir / "facebook-token.enc"

    def _fernet(self) -> Fernet:
        if not self.key_path.exists():
            if self.token_path.exists():
                raise RuntimeError("The Facebook credential key is missing. Replace the token to reconnect.")
            self.key_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                descriptor = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(Fernet.generate_key())
                    handle.flush()
                    os.fsync(handle.fileno())
        key = self.key_path.read_bytes().strip()
        return Fernet(key)

    def save(self, token: str) -> None:
        clean = token.strip()
        if len(clean) < 20 or re.search(r"\s", clean):
            raise ValueError("Enter a valid Facebook Page Access Token.")
        _atomic_bytes(self.token_path, self._fernet().encrypt(clean.encode("utf-8")))

    def load(self) -> str | None:
        if not self.token_path.exists():
            return None
        try:
            return self._fernet().decrypt(self.token_path.read_bytes()).decode("utf-8")
        except (InvalidToken, OSError, UnicodeDecodeError) as error:
            raise RuntimeError("The stored Facebook credential could not be decrypted.") from error

    def disconnect(self) -> None:
        try:
            self.token_path.unlink()
        except FileNotFoundError:
            pass

    def configured(self) -> bool:
        return self.token_path.exists()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward an authorization header to another destination.
        return None


def _decode_api_error(status: int, body: bytes, headers: Any, token: str) -> GraphAPIError:
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        payload = {}
    error = payload.get("error", {}) if isinstance(payload, dict) else {}
    retry_after = 0
    try:
        retry_after = int(headers.get("Retry-After", "0") or 0)
    except (TypeError, ValueError):
        pass
    return GraphAPIError(
        _safe_error(error.get("message") or f"Meta API request failed with HTTP {status}.", token),
        status=status,
        code=int(error.get("code", 0) or 0),
        subcode=int(error.get("error_subcode", 0) or 0),
        transient=bool(error.get("is_transient", False)),
        retry_after=retry_after,
    )


class MetaTransport:
    def request_json(
        self,
        method: str,
        url: str,
        *,
        token: str,
        params: dict[str, object] | None = None,
        timeout: int = 60,
    ) -> dict[str, object]:
        if params:
            encoded = urllib.parse.urlencode({key: value for key, value in params.items() if value is not None})
            url = f"{url}{'&' if '?' in url else '?'}{encoded}"
        request = urllib.request.Request(
            url,
            method=method,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise _decode_api_error(error.code, error.read(), error.headers, token) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise GraphAPIError(_safe_error(f"Meta API network error: {error.reason if hasattr(error, 'reason') else error}", token), transient=True) from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise GraphAPIError("Meta returned an unreadable response; the request outcome is uncertain.", transient=True) from None
        if not isinstance(payload, dict):
            raise GraphAPIError("Meta API returned an invalid response.")
        if "error" in payload:
            raise _decode_api_error(400, json.dumps(payload).encode(), {}, token)
        return payload

    def upload_file(
        self,
        url: str,
        path: Path,
        *,
        token: str,
        progress: Callable[[int], None] | None = None,
        timeout: int = 300,
    ) -> dict[str, object]:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host != "rupload.facebook.com" or parsed.username or parsed.password or parsed.port not in {None, 443}:
            raise GraphAPIError("Meta returned an invalid upload destination.")
        size = path.stat().st_size
        connection = http.client.HTTPSConnection(host, parsed.port or 443, timeout=timeout)
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        try:
            connection.putrequest("POST", target)
            connection.putheader("Authorization", f"OAuth {token}")
            connection.putheader("offset", "0")
            connection.putheader("file_size", str(size))
            connection.putheader("Content-Type", "application/octet-stream")
            connection.putheader("Content-Length", str(size))
            connection.endheaders()
            sent = 0
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    connection.send(chunk)
                    sent += len(chunk)
                    if progress:
                        progress(min(99, int(sent * 100 / max(size, 1))))
            response = connection.getresponse()
            body = response.read()
            if response.status >= 400:
                raise _decode_api_error(response.status, body, response.headers, token)
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or not payload.get("success"):
                raise GraphAPIError("Meta did not confirm the video transfer.")
            if progress:
                progress(100)
            return payload
        except GraphAPIError:
            raise
        except (OSError, TimeoutError, http.client.HTTPException, json.JSONDecodeError) as error:
            raise GraphAPIError(_safe_error(f"Meta upload network error: {error}", token), transient=True) from None
        finally:
            connection.close()


class MetaClient:
    def __init__(
        self,
        page_id: str = "",
        api_version: str = GRAPH_API_VERSION,
        transport: MetaTransport | None = None,
    ) -> None:
        self.page_id = page_id
        self.api_version = api_version
        self.transport = transport or MetaTransport()
        self.graph = f"https://graph.facebook.com/{api_version}"

    def test_connection(self, token: str) -> dict[str, object]:
        page = self.transport.request_json(
            "GET",
            f"{self.graph}/me",
            token=token,
            params={"fields": "id,name"},
        )
        actual_page_id = str(page.get("id", ""))
        if not actual_page_id.isdecimal() or int(actual_page_id) <= 0 or not str(page.get("name", "")).strip():
            raise GraphAPIError("The token did not resolve to a valid Facebook Page.", status=403)
        if self.page_id and actual_page_id != self.page_id:
            raise GraphAPIError("The token is not authorized for the configured Facebook Page.", status=403)
        expires_at: int | None = None
        scopes: list[str] = []
        app_token = os.environ.get("CARTOON_CLIPPER_META_APP_ACCESS_TOKEN", "").strip()
        if app_token:
            debug = self.transport.request_json(
                "GET",
                f"{self.graph}/debug_token",
                token=app_token,
                params={"input_token": token},
            ).get("data", {})
            if isinstance(debug, dict):
                if debug.get("is_valid") is False:
                    raise GraphAPIError("The Facebook Page Access Token is no longer valid.", code=190)
                expires_at = int(debug.get("expires_at", 0) or 0) or None
                raw_scopes = debug.get("scopes", [])
                if isinstance(raw_scopes, list):
                    scopes = [str(scope) for scope in raw_scopes]
        return {
            "page_id": actual_page_id,
            "page_name": str(page["name"]),
            "expires_at": expires_at,
            "scopes": scopes,
        }

    def start_reel(self, token: str) -> dict[str, object]:
        payload = self.transport.request_json(
            "POST",
            f"{self.graph}/{self.page_id}/video_reels",
            token=token,
            params={"upload_phase": "start"},
        )
        if not payload.get("video_id") or not payload.get("upload_url"):
            raise GraphAPIError("Meta did not return a Reel upload session.")
        return payload

    def upload_reel(self, token: str, upload_url: str, path: Path, progress: Callable[[int], None]) -> dict[str, object]:
        return self.transport.upload_file(upload_url, path, token=token, progress=progress)

    def finish_reel(self, token: str, video_id: str, description: str) -> dict[str, object]:
        payload = self.transport.request_json(
            "POST",
            f"{self.graph}/{self.page_id}/video_reels",
            token=token,
            params={
                "video_id": video_id,
                "upload_phase": "finish",
                "video_state": "PUBLISHED",
                "description": description[:2200],
            },
        )
        if not payload.get("success"):
            raise GraphAPIError("Meta did not accept the Reel publication request.")
        return payload

    def reel_status(self, token: str, video_id: str) -> dict[str, object]:
        return self.transport.request_json(
            "GET",
            f"{self.graph}/{video_id}",
            token=token,
            params={"fields": "status"},
        )


def _natural_key(value: str) -> list[object]:
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value)]


def _fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _segment_plan(duration: float, maximum: float = DOCUMENTED_REEL_SECONDS) -> list[tuple[float, float]]:
    if duration < MIN_REEL_SECONDS:
        return []
    if not MIN_REEL_SECONDS <= maximum <= MAX_REEL_SECONDS:
        raise ValueError("Reel duration limit is out of range.")
    count = max(1, math.ceil((duration - 0.001) / maximum))
    remainder = duration - maximum * (count - 1)
    # Only rebalance when the final part would fall below Meta's minimum.
    segment_duration = duration / count if count > 1 and remainder < MIN_REEL_SECONDS else maximum
    return [
        (round(index * segment_duration, 3), round(segment_duration if index < count - 1 else duration - index * segment_duration, 3))
        for index in range(count)
    ]


def _probe_media(path: Path) -> dict[str, object]:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    payload = json.loads(result.stdout)
    streams = payload.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if not isinstance(video, dict):
        raise ValueError("No playable video stream was found.")
    # Prefer video-stream duration so AAC encoder padding does not create an
    # unnecessary extra Reel segment at an exact 60/120-second boundary.
    duration = float(video.get("duration") or payload.get("format", {}).get("duration") or 0)
    frame_rate_text = str(video.get("avg_frame_rate") or "0/1")
    numerator, _, denominator = frame_rate_text.partition("/")
    frame_rate = float(numerator or 0) / max(float(denominator or 1), 1)
    # Metadata alone does not establish that a complete MP4 can be decoded.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-"],
        check=True, capture_output=True, timeout=7200,
    )
    return {
        "duration": duration,
        "codec": video.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"),
        "width": int(video.get("width", 0) or 0),
        "height": int(video.get("height", 0) or 0),
        "frame_rate": frame_rate,
        "has_audio": any(stream.get("codec_type") == "audio" for stream in streams),
        "audio_codec": next((stream.get("codec_name") for stream in streams if stream.get("codec_type") == "audio"), None),
    }


def _render_segment(source: Path, destination: Path, start: float, duration: float, media: dict[str, object]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".partial.mp4")
    video_filter = (
        "[0:v:0]split=2[background][foreground];"
        "[background]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:1[blurred];"
        "[foreground]scale=1080:1920:force_original_aspect_ratio=decrease[content];"
        "[blurred][content]overlay=(W-w)/2:(H-h)/2:shortest=1,setsar=1,fps=30,format=yuv420p,setpts=PTS-STARTPTS[video]"
    )
    filters = video_filter
    maps = ["-map", "[video]"]
    audio = []
    if media.get("has_audio"):
        filters += ";[0:a:0]aresample=async=1000:first_pts=0:osr=48000,asetpts=PTS-STARTPTS[audio]"
        maps += ["-map", "[audio]"]
        audio = ["-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000"]
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
        "-i", str(source), "-filter_complex", filters, *maps, "-sn", "-dn",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        *audio, "-movflags", "+faststart", "-avoid_negative_ts", "make_zero", "-t", f"{duration:.3f}", str(temporary),
    ]
    try:
        subprocess.run(command, check=True, timeout=7200)
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


class PublishingService:
    def __init__(
        self,
        base: Path,
        *,
        client: MetaClient | None = None,
        vault: TokenVault | None = None,
        probe: Callable[[Path], dict[str, object]] | None = None,
        renderer: Callable[[Path, Path, float, float, dict[str, object]], None] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.base = Path(base)
        self.output = self.base / "Output"
        self.queue_dir = self.output / "Queue"
        self.published_dir = self.output / "Published"
        self.failed_dir = self.output / "Failed"
        self.tmp_dir = self.base / "tmp" / "publishing"
        self.config = self.base / "Config"
        self.db_path = self.config / "publishing.db"
        self.client = client or MetaClient()
        self.vault = vault or TokenVault(self.config)
        self.probe = probe or _probe_media
        self.renderer = renderer or _render_segment
        self.now = now or time.time
        self.lock = threading.RLock()
        for directory in (self.queue_dir, self.published_dir, self.failed_dir, self.tmp_dir, self.config):
            directory.mkdir(parents=True, exist_ok=True)
        self._initialize_database()
        if isinstance(self.client, MetaClient):
            self.client.page_id = str(self._settings()["page_id"])
        (self.base / 'Input').mkdir(parents=True, exist_ok=True)
        self.source_auth = SourceAuthorizations(self.db_path, self.base / 'Input')

    @contextmanager
    def worker_lock(self, *, purpose: str = 'worker', blocking: bool = False):
        """An OS lock, released on process exit, serializes all publisher workers."""
        handle = (self.config / f"facebook-{purpose}.lock").open("a+b")
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                    acquired = True
                except BlockingIOError:
                    pass
            yield acquired
        finally:
            if acquired:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()

    def _db(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30, factory=ClosingSQLiteConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def _initialize_database(self) -> None:
        with self._db() as database:
            database.execute("PRAGMA journal_mode=WAL")
            database.executescript(
                """
                CREATE TABLE IF NOT EXISTS publishing_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    page_id TEXT NOT NULL,
                    page_name TEXT NOT NULL DEFAULT '',
                    auth_state TEXT NOT NULL DEFAULT 'disconnected',
                    auth_error TEXT NOT NULL DEFAULT '',
                    token_expires_at INTEGER,
                    connected_at INTEGER,
                    auto_enabled INTEGER NOT NULL DEFAULT 0,
                    paused INTEGER NOT NULL DEFAULT 0,
                    frequency_seconds INTEGER NOT NULL DEFAULT 3600,
                    next_scheduled_at INTEGER,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publishing_clips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    source_fingerprint TEXT NOT NULL,
                    source_size INTEGER NOT NULL,
                    source_mtime REAL NOT NULL,
                    segment_index INTEGER NOT NULL,
                    segment_count INTEGER NOT NULL,
                    segment_start REAL NOT NULL,
                    segment_duration REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'discovered',
                    approved INTEGER NOT NULL DEFAULT 0,
                    rights_confirmed INTEGER NOT NULL DEFAULT 0,
                    queue_position INTEGER NOT NULL,
                    manual_requested INTEGER NOT NULL DEFAULT 0,
                    publication_path TEXT NOT NULL DEFAULT '',
                    meta_video_id TEXT NOT NULL DEFAULT '',
                    meta_post_id TEXT NOT NULL DEFAULT '',
                    upload_url TEXT NOT NULL DEFAULT '',
                    progress INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at INTEGER,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    published_at INTEGER,
                    UNIQUE(source_fingerprint, segment_index)
                );
                CREATE TABLE IF NOT EXISTS publishing_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    clip_id INTEGER NOT NULL,
                    event TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(clip_id) REFERENCES publishing_clips(id)
                );
                CREATE INDEX IF NOT EXISTS publishing_queue_index
                    ON publishing_clips(state, approved, queue_position, next_attempt_at);
                """
            )
            now = int(self.now())
            # Additive migration: settings/media/history from older versions are untouched.
            database.execute("BEGIN IMMEDIATE")
            additions = {
                "publishing_settings": {"rate_limited_until": "INTEGER", "custom_order": "INTEGER NOT NULL DEFAULT 0", "publishing_mode": "TEXT NOT NULL DEFAULT 'manual'", "default_caption": "TEXT NOT NULL DEFAULT '{title} — Part {part} of {total_parts}'", "last_connection_test_at": "INTEGER", "automation_paused": "INTEGER NOT NULL DEFAULT 0", "reel_max_seconds": "INTEGER NOT NULL DEFAULT 60", "reel_90_verified": "INTEGER NOT NULL DEFAULT 0", "reel_90_verified_version": "TEXT NOT NULL DEFAULT ''"},
                "publishing_clips": {"resume_state": "TEXT NOT NULL DEFAULT ''", "publish_requested_at": "INTEGER", "finalization_authorized": "INTEGER NOT NULL DEFAULT 0", "origin_path": "TEXT NOT NULL DEFAULT ''", "origin_sha256": "TEXT NOT NULL DEFAULT ''", "authorization_id": "INTEGER", "authorization_snapshot": "TEXT NOT NULL DEFAULT ''", "approval_kind": "TEXT NOT NULL DEFAULT 'manual'", "queue_hold": "INTEGER NOT NULL DEFAULT 0"},
            }
            migrating_mode = False
            for table, columns in additions.items():
                existing = {row[1] for row in database.execute(f"PRAGMA table_info({table})")}
                for name, declaration in columns.items():
                    if name not in existing:
                        database.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                        if table == 'publishing_settings' and name == 'publishing_mode':
                            migrating_mode = True
                            database.execute('UPDATE publishing_settings SET auto_enabled=0, next_scheduled_at=NULL')
            if migrating_mode:
                # Preserve all session identifiers, but require a deliberate
                # operator action before resuming legacy in-flight writes.
                database.execute("""UPDATE publishing_clips SET queue_hold=1 WHERE
                    state IN ('preparing','ready','starting','initialized','uploading','uploaded')
                    OR (state='retry_wait' AND resume_state!='publishing')
                    OR (state='queued' AND manual_requested=1)""")
            database.execute(
                "INSERT OR IGNORE INTO publishing_settings (id, page_id, updated_at) VALUES (1, ?, ?)",
                ("", now),
            )

    def _settings(self, database: sqlite3.Connection | None = None) -> sqlite3.Row:
        if database is not None:
            return database.execute("SELECT * FROM publishing_settings WHERE id=1").fetchone()
        with self._db() as owned:
            return owned.execute("SELECT * FROM publishing_settings WHERE id=1").fetchone()

    @staticmethod
    def _verified_90(settings: sqlite3.Row) -> bool:
        return bool(settings['reel_90_verified'] and settings['reel_90_verified_version'] == GRAPH_API_VERSION)

    def connect(self, token: str, page_id: str = "") -> dict[str, object]:
        clean = token.strip()
        requested = str(page_id).strip()
        if len(clean) < 20 or re.search(r"\s", clean):
            raise ValueError("Enter a valid Facebook Page Access Token.")
        if requested and (not requested.isdecimal() or int(requested) <= 0):
            raise ValueError("Enter a valid numeric Facebook Page ID.")
        with self._db() as database:
            stored = str(self._settings(database)["page_id"])
            has_history = database.execute("SELECT 1 FROM publishing_clips LIMIT 1").fetchone() is not None
        if requested and stored and requested != stored and has_history:
            raise ValueError("This database has publishing history for another Page. Use a separate data directory for a new Page.")
        expected = requested or stored
        previous = getattr(self.client, "page_id", None)
        if isinstance(self.client, MetaClient):
            self.client.page_id = expected
        try:
            connection = self.client.test_connection(clean)
            actual = str(connection.get("page_id", ""))
            if not actual.isdecimal() or int(actual) <= 0:
                raise ValueError("The token did not resolve to a valid Facebook Page.")
            if expected and actual != expected:
                raise ValueError("The token is not authorized for the configured Facebook Page.")
            if stored and actual != stored and has_history:
                raise ValueError("This database has publishing history for another Page. Use a separate data directory for a new Page.")
        except GraphAPIError as error:
            if isinstance(self.client, MetaClient): self.client.page_id = previous
            raise GraphAPIError(_safe_error(error, clean), status=error.status, code=error.code, transient=error.transient) from None
        except Exception:
            if isinstance(self.client, MetaClient): self.client.page_id = previous
            raise
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired: raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            self.vault.save(clean)
            now = int(self.now())
            with self._db() as database:
                database.execute("""UPDATE publishing_settings SET page_id=?, page_name=?, auth_state='connected', auth_error='', token_expires_at=?, connected_at=?, last_connection_test_at=?, updated_at=? WHERE id=1""",
                    (actual, connection["page_name"], connection.get("expires_at"), now, now, now))
        if isinstance(self.client, MetaClient): self.client.page_id = actual
        return self.public_status()

    def test_connection(self) -> dict[str, object]:
        token = self.vault.load()
        if not token:
            raise ValueError("No Facebook Page Access Token is stored.")
        try:
            connection = self.client.test_connection(token)
        except GraphAPIError as error:
            if error.authorization_error:
                self._record_auth_error(error)
            raise
        expected = str(self._settings()["page_id"])
        if expected and str(connection.get("page_id", "")) != expected:
            raise GraphAPIError("The token is not authorized for the configured Facebook Page.", status=403)
        now = int(self.now())
        with self._db() as database:
            database.execute(
                """UPDATE publishing_settings SET page_name=?, auth_state='connected', auth_error='',
                   token_expires_at=?, last_connection_test_at=?, updated_at=? WHERE id=1""",
                (connection["page_name"], connection.get("expires_at"), now, now),
            )
        return self.public_status()

    def disconnect(self) -> dict[str, object]:
        with self._db() as database:
            database.execute("UPDATE publishing_settings SET auth_state='disconnected',auto_enabled=0 WHERE id=1")
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired: raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            self.vault.disconnect()
            now = int(self.now())
            with self._db() as database:
                database.execute(
                    """UPDATE publishing_settings SET page_name='', auth_state='disconnected', auth_error='',
                       token_expires_at=NULL, connected_at=NULL, auto_enabled=0, updated_at=? WHERE id=1""",
                    (now,),
                )
        return self.public_status()

    def update_settings(self, *, auto_enabled: object, paused: object, frequency_seconds: object, reel_max_seconds: object = None) -> dict[str, object]:
        if type(auto_enabled) is not bool or type(paused) is not bool:
            raise ValueError("Automatic uploading and pause must be true or false.")
        frequency = int(frequency_seconds)
        if frequency not in FREQUENCIES:
            raise ValueError("Select a supported upload frequency.")
        maximum = None
        if reel_max_seconds is not None:
            if type(reel_max_seconds) is not int or not 60 <= reel_max_seconds <= MAX_REEL_SECONDS:
                raise ValueError("Reel maximum must be a whole number from 60 to 90 seconds.")
            maximum = reel_max_seconds
        enabled = bool(auto_enabled)
        is_paused = bool(paused)
        now = int(self.now())
        next_upload = now + frequency if enabled else None
        if not enabled or is_paused:
            with self._db() as database:
                if not enabled:
                    database.execute('UPDATE publishing_settings SET auto_enabled=0 WHERE id=1')
                if is_paused:
                    database.execute('UPDATE publishing_settings SET paused=1 WHERE id=1')
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired:
                raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            with self._db() as database:
                current = self._settings(database)
                if enabled and (current["auth_state"] != "connected" or not self.vault.configured() or (current["token_expires_at"] and current["token_expires_at"] <= now)):
                    raise ValueError("Connect and test the Facebook Page before enabling automatic uploads.")
                last = database.execute("SELECT MAX(published_at) FROM publishing_clips WHERE state='published'").fetchone()[0]
                if enabled and last:
                    next_upload = max(now, int(last) + frequency)
                database.execute(
                    """UPDATE publishing_settings SET auto_enabled=?, paused=?, frequency_seconds=?,
                       reel_max_seconds=COALESCE(?,reel_max_seconds), next_scheduled_at=?, updated_at=? WHERE id=1""",
                    (int(enabled), int(is_paused), frequency, maximum, next_upload, now),
                )
        return self.public_status()

    def _event(self, database: sqlite3.Connection, clip_id: int, event: str, message: str = "") -> None:
        database.execute(
            "INSERT INTO publishing_history (clip_id, event, message, created_at) VALUES (?, ?, ?, ?)",
            (clip_id, event, _safe_error(message), int(self.now())),
        )

    def discover(self) -> int:
        candidates: list[Path] = []
        completed = {Path(marker.name.removesuffix(".done")).stem for marker in (self.base / "Processed").glob("*.done")}
        completed.update(marker.name.removesuffix('.done') for marker in (self.base / 'Processed').glob('*.done'))
        for status in (self.base / "Status").glob("*.status"):
            try:
                if "state=completed" in status.read_text(encoding="utf-8").splitlines():
                    completed.add(Path(status.name.removesuffix(".status")).stem)
            except OSError:
                continue
        if self.output.exists():
            for path in self.output.rglob("*.mp4"):
                try:
                    relative = path.relative_to(self.output)
                except ValueError:
                    continue
                if relative.parts and relative.parts[0] in {"Queue", "Published", "Failed"}:
                    continue
                if len(relative.parts) != 2 or relative.parts[0] not in completed or path.is_symlink() or not path.resolve().is_relative_to(self.output.resolve()):
                    continue
                if re.search(r"_Part_\d{3}\.mp4$", path.name, re.IGNORECASE):
                    candidates.append(path)
        candidates.sort(key=lambda path: _natural_key(path.relative_to(self.output).as_posix()))
        added = 0
        with self.lock:
            with self._db() as database:
                prior_origins = {(row['origin_path'], row['origin_sha256']) for row in database.execute(
                    "SELECT DISTINCT origin_path,origin_sha256 FROM publishing_clips WHERE origin_path!='' AND origin_sha256!=''")}
            for source in candidates:
                stat = source.stat()
                relative = source.relative_to(self.output).as_posix()
                with self._db() as database:
                    existing = database.execute(
                        "SELECT source_fingerprint,origin_path,meta_video_id,state FROM publishing_clips WHERE source_path=?",
                        (relative,),
                    ).fetchall()
                    if existing and any(row['origin_path'] or row['meta_video_id'] or row['state'] not in {'discovered','queued'} for row in existing):
                        continue
                try:
                    media = self.probe(source)
                    duration = float(media["duration"])
                    if media.get("codec") != "h264" or media.get("pix_fmt") != "yuv420p" or duration <= 0:
                        continue
                    fingerprint = _fingerprint(source)
                    if existing and any(row['source_fingerprint'] != fingerprint for row in existing):
                        continue
                    after = source.stat()
                    if (stat.st_size, stat.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        continue
                    segments = _segment_plan(duration, int(self._settings()["reel_max_seconds"]))
                    origin_path, origin_sha = self._verified_provenance(source, fingerprint)
                    if origin_path and (origin_path, origin_sha) in prior_origins:
                        # A regenerated episode keeps its old queue/history; changing
                        # clip length must not silently create a second publishing plan.
                        continue
                except (OSError, ValueError, KeyError, subprocess.SubprocessError, json.JSONDecodeError):
                    continue
                if not segments:
                    continue
                now = int(self.now())
                with self._db() as database:
                    position = int(database.execute("SELECT COALESCE(MAX(queue_position), 0) FROM publishing_clips").fetchone()[0])
                    for index, (start, segment_duration) in enumerate(segments, start=1):
                        try:
                            cursor = database.execute(
                                """INSERT INTO publishing_clips
                                   (source_path, source_name, source_fingerprint, source_size, source_mtime,
                                    segment_index, segment_count, segment_start, segment_duration, queue_position,
                                    created_at, updated_at, origin_path, origin_sha256)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    relative, source.name, fingerprint, stat.st_size, stat.st_mtime,
                                    index, len(segments), start, segment_duration, position + index, now, now, origin_path, origin_sha,
                                ),
                            )
                        except sqlite3.IntegrityError:
                            if origin_path:
                                database.execute("""UPDATE publishing_clips SET origin_path=?,origin_sha256=?
                                    WHERE source_fingerprint=? AND segment_index=? AND source_path=?
                                    AND origin_path='' AND meta_video_id='' AND state IN ('discovered','queued')""",
                                    (origin_path, origin_sha, fingerprint, index, relative))
                            continue
                        self._event(database, int(cursor.lastrowid), "discovered", "Validated master clip discovered.")
                        added += 1
            if added:
                with self._db() as database:
                    if not self._settings(database)["custom_order"]:
                        rows = database.execute("SELECT id, source_path, segment_index FROM publishing_clips").fetchall()
                        for position, row in enumerate(sorted(rows, key=lambda row: (_natural_key(row["source_path"]), row["segment_index"])), 1):
                            database.execute("UPDATE publishing_clips SET queue_position=? WHERE id=?", (position, row["id"]))
        self.queue_authorized()
        return added

    def _verified_provenance(self, clip: Path, fingerprint: str) -> tuple[str, str]:
        manifest = clip.parent / '.cartoon-clipper-provenance.json'
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
            if not verify_provenance(self.base, data):
                return '', ''
            origin = self.source_auth.canonical(data['input_path'])
            sha = data['input_sha256']
            if data.get('version') != 1 or not re.fullmatch('[0-9a-f]{64}', sha) or data['clips'].get(clip.name) != fingerprint:
                return '', ''
            if _fingerprint(self.base / 'Input' / origin) != sha:
                return '', ''
            return origin, sha
        except (OSError, ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
            return '', ''

    def queue_authorized(self) -> int:
        with self._db() as db:
            rows = db.execute("""SELECT id,origin_path,origin_sha256,authorization_id,queue_hold FROM publishing_clips
                WHERE origin_path!='' AND (state='discovered' AND approved=0 OR
                (authorization_id IS NULL AND state IN ('queued','preparing','ready','starting','initialized','uploading','uploaded','retry_wait','publishing')))""").fetchall()
        automatic = self._settings()['publishing_mode'] == 'approved_sources'
        count = 0
        for row in rows:
            try:
                source = self.base / 'Input' / self.source_auth.canonical(row['origin_path'])
                if _fingerprint(source) != row['origin_sha256']:
                    continue
                matches = self.source_auth.resolve(row['origin_path'])
                rights_matches = self.source_auth.resolve(row['origin_path'], require_auto=False)
            except (OSError, ValueError):
                continue
            selected = row['authorization_id']
            if selected is None and rights_matches:
                selected = (matches or rights_matches)[0]
                snapshot = next((source for source in self.source_auth.list() if source['id'] == selected), None)
                if snapshot is None:
                    continue
                with self._db() as db:
                    db.execute('UPDATE publishing_clips SET authorization_id=?,authorization_snapshot=? WHERE id=? AND authorization_id IS NULL', (selected,json.dumps(snapshot,sort_keys=True),row['id']))
            if selected is not None and selected in rights_matches:
                with self._db() as db:
                    db.execute("UPDATE source_authorizations SET last_scanned=datetime('now') WHERE id=?", (selected,))
            if automatic and not row['queue_hold'] and selected in matches:
                with self._db() as db:
                    result = db.execute("UPDATE publishing_clips SET state='queued',approved=1,rights_confirmed=1,approval_kind='source',authorization_id=?,updated_at=? WHERE id=? AND state='discovered' AND approved=0", (selected,int(self.now()),row['id']))
                    count += result.rowcount
                    if result.rowcount:
                        self._event(db,row['id'],'source_authorized','Automatically queued under a source authorization.')
        return count

    def set_publishing_mode(self, mode: str) -> dict[str, object]:
        if mode not in {'manual', 'review_first', 'approved_sources'}:
            raise ValueError('Select a valid publishing mode.')
        if mode != 'approved_sources':
            with self._db() as db:
                db.execute('UPDATE publishing_settings SET publishing_mode=? WHERE id=1', (mode,))
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired:
                raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            with self._db() as db:
                db.execute('UPDATE publishing_settings SET publishing_mode=?,updated_at=? WHERE id=1', (mode,int(self.now())))
        return self.public_status()

    def change_source(self, ident: int, *, revoke: bool = False, enabled: bool = False, auto_publish: bool = False) -> None:
        # Serialize authorization changes with outbound actions. Once this call
        # returns, no later action can use the old authorization snapshot.
        # Commit restrictions first so a worker leaving an in-flight request
        # cannot begin another while the operator waits for the action lock.
        restrictive = revoke or enabled is False or auto_publish is False
        if restrictive:
            if revoke:
                self.source_auth.revoke(ident)
            else:
                self.source_auth.set_controls(ident, enabled=enabled, auto_publish=auto_publish)
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired:
                raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            if not restrictive:
                self.source_auth.set_controls(ident, enabled=enabled, auto_publish=auto_publish)

    def set_automation_paused(self, paused: bool) -> dict[str, object]:
        if type(paused) is not bool:
            raise ValueError('Automation pause must be true or false.')
        if paused:
            with self._db() as db:
                db.execute('UPDATE publishing_settings SET automation_paused=1 WHERE id=1')
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired:
                raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            with self._db() as db:
                db.execute('UPDATE publishing_settings SET automation_paused=? WHERE id=1', (int(paused),))
        return self.public_status()

    def bulk_action(self, ids: list[int], action: str) -> dict[str, object]:
        if not ids or any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
            raise ValueError('Select one or more distinct clips.')
        if action not in {'approve', 'pause', 'resume', 'skip', 'remove'}:
            raise ValueError('Unsupported bulk action.')
        if action == 'pause':
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                existing = db.execute('SELECT id,state FROM publishing_clips WHERE id IN ('+','.join('?' for _ in ids)+')', ids).fetchall()
                if len(existing) != len(ids) or any(row['state'] in {'published','failed'} for row in existing):
                    raise ValueError('Published or failed sessions require individual review.')
                db.execute('UPDATE publishing_clips SET queue_hold=1 WHERE id IN ('+','.join('?' for _ in ids)+')',ids)
        with self.worker_lock(purpose='authorization', blocking=True) as acquired:
            if not acquired:
                raise RuntimeError('A publishing operation is in progress. Try again shortly.')
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                rows = db.execute('SELECT * FROM publishing_clips WHERE id IN ('+','.join('?' for _ in ids)+')', ids).fetchall()
                if len(rows) != len(ids):
                    raise ValueError('One or more clips no longer exist.')
                for row in rows:
                    if row['state'] in {'published','failed'}:
                        raise ValueError('Published or failed sessions require individual review.')
                    if action in {'skip','remove','approve'} and (row['state'] not in {'queued','discovered'} or row['meta_video_id']):
                        raise ValueError('An existing Meta session cannot be removed, skipped, or replaced.')
                    if action == 'approve':
                        if row['state'] != 'discovered' or not row['origin_path']:
                            raise ValueError('Bulk approval requires a verified original source.')
                        source = self.base/'Input'/self.source_auth.canonical(row['origin_path'])
                        matches = self.source_auth.resolve(row['origin_path'], require_auto=False)
                        if _fingerprint(source) != row['origin_sha256'] or not matches or (row['authorization_id'] is not None and row['authorization_id'] not in matches):
                            raise ValueError('A selected source has no active documented authorization.')
                        auth_id = row['authorization_id'] if row['authorization_id'] is not None else matches[0]
                        snapshot = row['authorization_snapshot'] or json.dumps(next(source for source in self.source_auth.list() if source['id']==auth_id),sort_keys=True)
                        db.execute("UPDATE publishing_clips SET state='queued',approved=1,rights_confirmed=1,approval_kind='source_review',authorization_id=?,authorization_snapshot=?,queue_hold=0 WHERE id=?", (auth_id,snapshot,row['id']))
                    elif action in {'pause','resume'}:
                        db.execute('UPDATE publishing_clips SET queue_hold=? WHERE id=?', (int(action=='pause'),row['id']))
                    elif action == 'skip':
                        db.execute("UPDATE publishing_clips SET state='skipped',queue_hold=1 WHERE id=?", (row['id'],))
                    else:
                        db.execute("UPDATE publishing_clips SET state='discovered',approved=0,rights_confirmed=0,queue_hold=1 WHERE id=?", (row['id'],))
                    self._event(db,row['id'],'bulk_'+action,'Queue action applied.')
        return self.public_status()

    @staticmethod
    def _validate_caption(template: str) -> None:
        allowed = {'series','episode','title','part','total_parts','date','source'}
        for _, field, spec, conversion in string.Formatter().parse(template):
            if field is not None and (field not in allowed or spec or conversion):
                raise ValueError('Caption contains an unsupported placeholder.')
        if len(template) > 2200:
            raise ValueError('Caption template is too long.')

    def set_caption(self, template: str) -> dict[str, object]:
        self._validate_caption(template)
        with self._db() as db:
            db.execute('UPDATE publishing_settings SET default_caption=? WHERE id=1', (template,))
        return self.public_status()

    def _caption(self, clip: sqlite3.Row) -> str:
        source = next((row for row in self.source_auth.list() if row['id']==clip['authorization_id']), None)
        template = (source['caption'] if source else '') or self._settings()['default_caption']
        self._validate_caption(template)
        title = Path(clip['origin_path'] or clip['source_name']).stem
        if source and (re.fullmatch(r'[0-9a-fA-F-]{32,36}', title) or re.fullmatch(r'(?i)(img|dsc|vid|pxl|mov)[_-]?\d+', title)):
            title = source['series'] or source['name']
        part, total = clip['segment_index'], clip['segment_count']
        if clip['origin_path']:
            with self._db() as db:
                siblings = db.execute('SELECT id,source_name,segment_index FROM publishing_clips WHERE origin_path=? AND origin_sha256=?', (clip['origin_path'],clip['origin_sha256'])).fetchall()
            ordered = sorted(siblings, key=lambda row: (_natural_key(row['source_name']),row['segment_index']))
            if ordered:
                part = next((index for index,row in enumerate(ordered,1) if row['id']==clip['id']),part)
                total = len(ordered)
        values = {'series': source['series'] if source else '', 'episode': title, 'title': title,
                  'part': part, 'total_parts': total,
                  'date': datetime.datetime.fromtimestamp(self.now()).date().isoformat(),
                  'source': source['name'] if source else title}
        description = template.format_map(values)
        if source and source['rights_basis'] in {'licensed','public_domain'}:
            attribution = '\n' + source['reference']
            description = description[:2200-len(attribution)] + attribution
        return description[:2200]

    def _source_permits(self, clip: sqlite3.Row) -> bool:
        if clip['authorization_id'] is None:
            return True
        try:
            path = self.base / 'Input' / self.source_auth.canonical(clip['origin_path'])
            return _fingerprint(path) == clip['origin_sha256'] and clip['authorization_id'] in self.source_auth.resolve(clip['origin_path'], require_auto=clip['approval_kind']=='source')
        except (OSError, ValueError):
            return False

    def _manual_90_trial_permits(self, clip: sqlite3.Row) -> bool:
        if not clip['authorization_id'] or not clip['origin_path'] or not self._source_permits(clip):
            return False
        return any(source['id'] == clip['authorization_id'] and source['rights_basis'] in {'original', 'licensed'}
                   for source in self.source_auth.list())

    def approve(self, clip_id: int, *, rights_confirmed: bool) -> dict[str, object]:
        if rights_confirmed is not True:
            raise ValueError("Confirm that this clip is authorized for distribution before approving it.")
        now = int(self.now())
        with self._db() as database:
            database.execute("BEGIN IMMEDIATE")
            clip = database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
            if not clip:
                raise KeyError("Publishing clip not found.")
            if clip["state"] not in {"discovered", "uploaded"} or clip["approved"]:
                raise ValueError("This clip is already approved. Use its existing queue or retry controls.")
            database.execute(
                """UPDATE publishing_clips SET approved=1, rights_confirmed=1, state=CASE WHEN state='discovered' THEN 'queued' ELSE state END,
                   last_error='', next_attempt_at=NULL, updated_at=? WHERE id=?""",
                (now, clip_id),
            )
            self._event(database, clip_id, "approved", "Distribution rights confirmed and clip approved.")
        return self.public_status()

    def resume_uploaded(self, clip_id: int) -> dict[str, object]:
        """Explicitly authorize a legacy uploaded session; the worker checks Meta first."""
        with self._db() as database:
            database.execute("BEGIN IMMEDIATE")
            clip = database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
            if not clip:
                raise KeyError("Publishing clip not found.")
            if not clip["approved"] or not clip["rights_confirmed"]:
                raise ValueError("Approve the clip and confirm distribution rights first.")
            if clip["state"] != "uploaded" or not clip["meta_video_id"] or clip["publish_requested_at"]:
                raise ValueError("Only an uploaded session with no recorded finish request can be resumed. Review other sessions in Meta.")
            settings = self._settings(database)
            if settings["paused"] or settings["auth_state"] != "connected" or not self.vault.configured() or (settings["token_expires_at"] and settings["token_expires_at"] <= self.now()):
                raise ValueError("Connect the Page and resume the queue before resuming this session.")
            database.execute("UPDATE publishing_clips SET finalization_authorized=1, manual_requested=1, queue_hold=0, next_attempt_at=NULL, retry_count=0, updated_at=? WHERE id=?", (int(self.now()), clip_id))
            self._event(database, clip_id, "resume_uploaded", "Operator requested reconciliation and publication of the existing upload.")
        return self.public_status()

    def publish_now(self, clip_id: int) -> dict[str, object]:
        with self._db() as database:
            clip = database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
            if not clip:
                raise KeyError("Publishing clip not found.")
            if not clip["approved"] or not clip["rights_confirmed"]:
                raise ValueError("Approve the clip and confirm distribution rights first.")
            if clip["state"] != "queued":
                raise ValueError("Publish Now is only available for queued clips. Use Retry for failed uploads.")
            settings = self._settings(database)
            if settings["auth_state"] != "connected" or not self.vault.configured() or (settings["token_expires_at"] and settings["token_expires_at"] <= int(self.now())):
                raise ValueError("Connect and test the Facebook Page before publishing.")
            if settings["paused"]:
                raise ValueError("Resume the Facebook queue before using Publish Now.")
            if float(clip['segment_duration']) > int(settings['reel_max_seconds']) + 0.1:
                raise ValueError("This Reel exceeds the selected duration limit. Review its existing queue entry before publishing.")
            if float(clip['segment_duration']) > DOCUMENTED_REEL_SECONDS and not self._verified_90(settings):
                if not self._manual_90_trial_permits(clip):
                    raise ValueError("A 90-second manual trial requires an original or licensed source.")
            database.execute(
                """UPDATE publishing_clips SET manual_requested=1,
                   next_attempt_at=NULL, last_error='', updated_at=? WHERE id=?""",
                (int(self.now()), clip_id),
            )
            self._event(database, clip_id, "publish_now", "Manual publication requested.")
        return self.public_status()

    def check_session(self, clip_id: int) -> dict[str, object]:
        """Read Meta status without changing the session or sending finish."""
        with self._db() as database:
            clip = database.execute("SELECT meta_video_id FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
        if not clip:
            raise KeyError("Publishing clip not found.")
        video_id = str(clip["meta_video_id"])
        if not video_id:
            raise ValueError("This clip has no saved Meta video ID to check.")
        token = self.vault.load()
        if not token:
            raise ValueError("Connect the Facebook Page before checking this session.")
        status = self.client.reel_status(token, video_id)
        def safe_phase(name: str) -> str:
            value = self._phase(status, name)
            return value if re.fullmatch(r"[a-z_]{1,40}", value) else ""
        return {"video_id": video_id, "uploading": safe_phase("uploading_phase"),
                "processing": safe_phase("processing_phase"), "publishing": safe_phase("publishing_phase")}

    def retry(self, clip_id: int) -> dict[str, object]:
        now = int(self.now())
        with self._db() as database:
            database.execute("BEGIN IMMEDIATE")
            clip = database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
            if not clip:
                raise KeyError("Publishing clip not found.")
            if clip["state"] not in {"failed", "retry_wait"}:
                raise ValueError("Only failed uploads can be retried.")
            if clip["resume_state"] == "starting" or (clip["meta_video_id"] and clip["resume_state"] not in ACTIVE_STATES):
                raise ValueError("The Meta request outcome needs review. Do not create another Reel; check this session in Meta first.")
            publication = Path(str(clip["publication_path"])) if clip["publication_path"] else None
            if publication and publication.exists() and publication.parent == self.failed_dir:
                queued_path = self.queue_dir / publication.name
                shutil.move(str(publication), queued_path)
                publication = queued_path
            database.execute(
                """UPDATE publishing_clips SET state=?, manual_requested=1, publication_path=?,
                   next_attempt_at=NULL, last_error='', updated_at=? WHERE id=?""",
                (clip["resume_state"] or "queued", str(publication or ""), now, clip_id),
            )
            self._event(database, clip_id, "retry", "Manual retry requested.")
        return self.public_status()

    def reorder(self, clip_ids: list[int]) -> dict[str, object]:
        if not clip_ids or len(set(clip_ids)) != len(clip_ids):
            raise ValueError("Provide each queued clip exactly once.")
        with self._db() as database:
            rows = database.execute(
                f"SELECT id FROM publishing_clips WHERE approved=1 AND state IN ({','.join('?' for _ in WAITING_STATES)}) ORDER BY queue_position",
                tuple(WAITING_STATES),
            ).fetchall()
            expected = {int(row["id"]) for row in rows}
            if set(clip_ids) != expected:
                raise ValueError("Reorder request must include every waiting approved clip exactly once.")
            for position, clip_id in enumerate(clip_ids, start=1):
                database.execute(
                    "UPDATE publishing_clips SET queue_position=?, updated_at=? WHERE id=?",
                    (position, int(self.now()), clip_id),
                )
            database.execute("UPDATE publishing_settings SET custom_order=1 WHERE id=1")
        return self.public_status()

    def _public_clip(self, row: sqlite3.Row) -> dict[str, object]:
        return {
            "id": int(row["id"]),
            "name": row["source_name"],
            "segment_index": int(row["segment_index"]),
            "segment_count": int(row["segment_count"]),
            "segment_start": float(row["segment_start"]),
            "segment_duration": float(row["segment_duration"]),
            "state": row["state"],
            "approved": bool(row["approved"]),
            "rights_confirmed": bool(row["rights_confirmed"]),
            "position": int(row["queue_position"]),
            "manual_requested": bool(row["manual_requested"]),
            "progress": int(row["progress"]),
            "retry_count": int(row["retry_count"]),
            "next_attempt_at": row["next_attempt_at"],
            "last_error": row["last_error"],
            "meta_post_id": row["meta_post_id"],
            "meta_video_id": row["meta_video_id"],
            "origin_path": row['origin_path'],
            "authorization_id": row['authorization_id'],
            "authorization_details": json.loads(row['authorization_snapshot']) if row['authorization_snapshot'] else None,
            "approval_kind": row['approval_kind'],
            "queue_hold": bool(row['queue_hold']),
            "retry_allowed": row["state"] in {"failed", "retry_wait"} and row["resume_state"] != "starting",
            "resume_uploaded_allowed": row["state"] == "uploaded" and bool(row["meta_video_id"]) and not row["publish_requested_at"] and not row["finalization_authorized"],
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
            "published_at": row["published_at"],
        }

    def public_status(self) -> dict[str, object]:
        with self._db() as database:
            settings = self._settings(database)
            queue = database.execute(
                "SELECT * FROM publishing_clips WHERE state!='published' ORDER BY queue_position, id"
            ).fetchall()
            history = database.execute(
                "SELECT * FROM publishing_clips WHERE state='published' ORDER BY published_at DESC, id DESC LIMIT 100"
            ).fetchall()
            counts = {
                "waiting": int(database.execute(
                    f"SELECT COUNT(*) FROM publishing_clips WHERE approved=1 AND state IN ({','.join('?' for _ in WAITING_STATES)})",
                    tuple(WAITING_STATES),
                ).fetchone()[0]),
                "approval": int(database.execute("SELECT COUNT(*) FROM publishing_clips WHERE approved=0 AND state='discovered'").fetchone()[0]),
                "published": int(database.execute("SELECT COUNT(*) FROM publishing_clips WHERE state='published'").fetchone()[0]),
                "failed": int(database.execute("SELECT COUNT(*) FROM publishing_clips WHERE state='failed'").fetchone()[0]),
            }
            current = database.execute(
                f"SELECT * FROM publishing_clips WHERE state IN ({','.join('?' for _ in ACTIVE_STATES)}) ORDER BY updated_at DESC LIMIT 1",
                tuple(ACTIVE_STATES),
            ).fetchone()
            expires_at = settings["token_expires_at"]
            if expires_at and int(expires_at) <= int(self.now()):
                auth_state = "expired"
            else:
                auth_state = settings["auth_state"]
            return {
                "connection": {
                    "connected": self.vault.configured() and auth_state == "connected",
                    "credential_present": self.vault.configured(),
                    "state": auth_state,
                    "page_name": settings["page_name"],
                    "page_id": settings["page_id"],
                    "token_expires_at": expires_at,
                    "last_connection_test_at": settings['last_connection_test_at'],
                    "expiration_known": expires_at is not None,
                    "error": settings["auth_error"],
                },
                "settings": {
                    "auto_enabled": bool(settings["auto_enabled"]),
                    "reel_max_seconds": int(settings["reel_max_seconds"]),
                    "reel_90_verified": self._verified_90(settings),
                    "publishing_mode": settings['publishing_mode'],
                    "automation_paused": bool(settings['automation_paused']),
                    "default_caption": settings['default_caption'],
                    "paused": bool(settings["paused"]),
                    "frequency_seconds": int(settings["frequency_seconds"]),
                    "next_scheduled_at": settings["next_scheduled_at"],
                    "rate_limited_until": settings["rate_limited_until"],
                },
                "counts": counts,
                "current": self._public_clip(current) if current else None,
                "queue": [self._public_clip(row) for row in queue],
                "history": [self._public_clip(row) for row in history],
            }

    def _record_auth_error(self, error: GraphAPIError) -> None:
        state = "expired" if error.code == 190 else "authorization_error"
        try:
            token = self.vault.load() or ""
        except (RuntimeError, OSError, ValueError):
            token = ""
        with self._db() as database:
            database.execute(
                "UPDATE publishing_settings SET auth_state=?, auth_error=?, auto_enabled=0, updated_at=? WHERE id=1",
                (state, _safe_error(error, token), int(self.now())),
            )

    def _update_clip(self, clip_id: int, **values: object) -> None:
        values["updated_at"] = int(self.now())
        assignment = ", ".join(f"{key}=?" for key in values)
        with self._db() as database:
            database.execute(
                f"UPDATE publishing_clips SET {assignment} WHERE id=?",
                (*values.values(), clip_id),
            )

    def _prepare(self, clip: sqlite3.Row) -> sqlite3.Row:
        source = self.output / clip["source_path"]
        if not source.resolve().is_relative_to(self.output.resolve()) or _fingerprint(source) != clip["source_fingerprint"]:
            raise ValueError("The master changed after approval. Review the newly discovered clip before publishing.")
        media = self.probe(source)
        name = f"{source.stem}__{clip['source_fingerprint'][:10]}_Reel_{clip['segment_index']:02d}of{clip['segment_count']:02d}.mp4"
        destination = self.queue_dir / name
        maximum = int(self._settings()["reel_max_seconds"])
        if float(clip["segment_duration"]) > maximum + 0.1:
            raise ValueError("This queued Reel exceeds the current duration limit. Restore its approved limit or review a supported fallback.")
        intact = (int(clip["segment_count"]) == 1 and float(clip["segment_start"]) == 0
                  and abs(float(media["duration"]) - float(clip["segment_duration"])) <= 0.15
                  and media.get("codec") == "h264" and media.get("pix_fmt") == "yuv420p"
                  and int(media.get("width", 0)) * 16 == int(media.get("height", 0)) * 9
                  and int(media.get("width", 0)) >= 540 and int(media.get("height", 0)) >= 960
                  and 24 <= float(media.get("frame_rate", 0)) <= 60
                  and (not media.get("has_audio") or media.get("audio_codec") == "aac"))
        self._update_clip(int(clip["id"]), state="preparing", progress=1, publication_path=str(destination))
        if intact and not destination.exists():
            temporary = destination.with_suffix('.partial.mp4')
            try:
                shutil.copyfile(source, temporary)
                if _fingerprint(temporary) != clip['source_fingerprint']:
                    raise ValueError("The master changed while preparing its Reel copy. Review the source before publishing.")
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        elif not intact and not destination.exists():
            self.renderer(source, destination, float(clip["segment_start"]), float(clip["segment_duration"]), media)
        if intact and _fingerprint(destination) != clip['source_fingerprint']:
            raise ValueError("The queued Reel copy does not match its approved master.")
        rendered = self.probe(destination)
        if (
            rendered.get("codec") != "h264"
            or rendered.get("pix_fmt") != "yuv420p"
            or int(rendered.get("width", 0)) < 540
            or int(rendered.get("height", 0)) < 960
            or not 4 <= float(rendered.get("duration", 0)) <= maximum + 0.1
            or not 24 <= float(rendered.get("frame_rate", 0)) <= 60
            or int(rendered.get("width", 0)) * 16 != int(rendered.get("height", 0)) * 9
            or abs(float(rendered.get("duration", 0)) - float(clip["segment_duration"])) > 0.15
            or bool(rendered.get("has_audio")) != bool(media.get("has_audio"))
        ):
            raise ValueError("The derived Reel failed Meta compatibility validation.")
        self._update_clip(int(clip["id"]), state="ready", progress=3, publication_path=str(destination))
        with self._db() as database:
            return database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip["id"],)).fetchone()

    @staticmethod
    def _phase(status: dict[str, object], name: str) -> str:
        value = status.get("status", {})
        if not isinstance(value, dict):
            return ""
        phase = value.get(name, {})
        return str(phase.get("status", "")) if isinstance(phase, dict) else ""

    def _published_confirmed(self, status: dict[str, object]) -> bool:
        details = status.get("status", {})
        if not isinstance(details, dict):
            return False
        return self._phase(status, "publishing_phase") == "complete"

    def _fail_clip(self, clip: sqlite3.Row, error: Exception) -> None:
        clip_id = int(clip["id"])
        try:
            token = self.vault.load() or ""
        except RuntimeError:
            token = ""
        message = _safe_error(error, token)
        if isinstance(error, GraphAPIError) and error.authorization_error:
            self._record_auth_error(error)
        retryable = isinstance(error, GraphAPIError) and error.retryable
        resume_state = str(clip["state"])
        # A rejected request (429/auth/invalid parameter) did not create a session.
        # A lost start response might have created one. Hold it for review forever
        # rather than creating another remote video automatically or on Retry.
        if resume_state == "starting":
            if isinstance(error, GraphAPIError) and (error.status in {400, 401, 403, 429} or error.code in AUTH_ERROR_CODES | RATE_LIMIT_CODES):
                resume_state = "ready"
            else:
                retryable = False
                message = "Meta initialization outcome is unknown. Review the Page in Meta before any further action. " + message
        retries = int(clip["retry_count"]) + 1
        if retries > 10 and resume_state != "publishing":
            retryable = False
        if retryable:
            delay = max(error.retry_after, min(43200, 60 * (2 ** min(retries - 1, 9))))
            if error.status == 429 or error.code in RATE_LIMIT_CODES:
                with self._db() as database:
                    database.execute("UPDATE publishing_settings SET rate_limited_until=? WHERE id=1", (int(self.now()) + delay,))
            self._update_clip(
                clip_id,
                state="retry_wait",
                retry_count=retries,
                next_attempt_at=int(self.now()) + delay,
                last_error=message,
                resume_state=resume_state,
            )
            return
        publication = Path(str(clip["publication_path"])) if clip["publication_path"] else None
        failed_path = publication
        if publication and publication.exists() and publication.parent == self.queue_dir:
            failed_path = self.failed_dir / publication.name
            shutil.move(str(publication), failed_path)
        self._update_clip(
            clip_id,
            state="failed",
            publication_path=str(failed_path or ""),
            last_error=message,
            resume_state=resume_state,
            retry_count=retries,
        )

    def _candidate(self) -> sqlite3.Row | None:
        now = int(self.now())
        with self._db() as database:
            settings = self._settings(database)
            if settings["paused"]:
                return None
            if settings["auth_state"] != "connected" or not self.vault.configured():
                return None
            if settings["token_expires_at"] and settings["token_expires_at"] <= now:
                return None
            if settings["rate_limited_until"] and settings["rate_limited_until"] > now:
                return None
            # A retry retains its phase and is selected ahead of later episodes.
            retries = database.execute("SELECT * FROM publishing_clips WHERE state='retry_wait' AND approved=1 AND rights_confirmed=1 AND (resume_state!='uploaded' OR finalization_authorized=1) ORDER BY queue_position").fetchall()
            for retry in retries:
                if float(retry['segment_duration']) > DOCUMENTED_REEL_SECONDS and not (self._verified_90(settings) or retry['manual_requested']):
                    continue
                if (retry['queue_hold'] and retry['resume_state'] != 'publishing') or (retry['authorization_id'] is not None and retry['resume_state'] != 'publishing' and not self._source_permits(retry)):
                    continue
                if retry["next_attempt_at"] and retry["next_attempt_at"] > now:
                    continue
                database.execute("UPDATE publishing_clips SET state=? WHERE id=?", (retry["resume_state"] or "queued", retry["id"]))
                return database.execute("SELECT * FROM publishing_clips WHERE id=?", (retry["id"],)).fetchone()
            placeholders = ",".join("?" for _ in ACTIVE_STATES)
            active_rows = database.execute(
                f"SELECT * FROM publishing_clips WHERE approved=1 AND rights_confirmed=1 AND state IN ({placeholders}) AND (state!='uploaded' OR finalization_authorized=1) ORDER BY updated_at",
                tuple(ACTIVE_STATES),
            ).fetchall()
            for active in active_rows:
                if float(active['segment_duration']) > DOCUMENTED_REEL_SECONDS and not (self._verified_90(settings) or active['manual_requested']):
                    continue
                if (active['queue_hold'] and active['state'] != 'publishing') or (active['authorization_id'] is not None and active['state'] != 'publishing' and not self._source_permits(active)):
                    continue
                if active["next_attempt_at"] and active["next_attempt_at"] > now:
                    continue
                return active
            manuals = database.execute(
                """SELECT * FROM publishing_clips WHERE approved=1 AND rights_confirmed=1 AND manual_requested=1
                   AND state='queued' AND queue_hold=0 AND (next_attempt_at IS NULL OR next_attempt_at<=?)
                   ORDER BY queue_position""",
                (now,),
            ).fetchall()
            for manual in manuals:
                if float(manual['segment_duration']) <= int(settings['reel_max_seconds']) + 0.1 and self._source_permits(manual):
                    return manual
            if not settings["auto_enabled"] or settings['automation_paused'] or settings['publishing_mode'] != 'approved_sources' or not settings["next_scheduled_at"] or int(settings["next_scheduled_at"]) > now:
                return None
            order = "queue_position" if settings['custom_order'] else "(SELECT COALESCE(priority,0) FROM source_authorizations WHERE id=publishing_clips.authorization_id) DESC, queue_position"
            queued = database.execute(
                """SELECT * FROM publishing_clips WHERE approved=1 AND rights_confirmed=1
                   AND approval_kind='source' AND state='queued' AND queue_hold=0 AND (next_attempt_at IS NULL OR next_attempt_at<=?)
                   ORDER BY """ + order,
                (now,),
            ).fetchall()
            return next((row for row in queued if float(row['segment_duration']) <= int(settings['reel_max_seconds']) + 0.1 and (float(row['segment_duration']) <= DOCUMENTED_REEL_SECONDS or self._verified_90(settings)) and self._source_permits(row)), None)

    def run_once(self) -> bool:
        with self.worker_lock() as acquired:
            return self._run_locked() if acquired else False

    def _can_send(self, clip_id: int) -> bool:
        settings = self._settings()
        with self._db() as db:
            clip = db.execute('SELECT * FROM publishing_clips WHERE id=?', (clip_id,)).fetchone()
        return bool(clip and clip['approved'] and clip['rights_confirmed'] and not clip['queue_hold'] and not settings["paused"] and settings["auth_state"] == "connected" and self.vault.configured()
                    and (float(clip['segment_duration']) <= DOCUMENTED_REEL_SECONDS or self._verified_90(settings) or (clip['manual_requested'] and self._manual_90_trial_permits(clip)))
                    and (not settings["token_expires_at"] or settings["token_expires_at"] > self.now())
                    and (clip['authorization_id'] is None or (self._source_permits(clip) and (clip['approval_kind'] != 'source' or clip['manual_requested'] or (settings['auto_enabled'] and not settings['automation_paused'] and settings['publishing_mode']=='approved_sources')))))

    def _run_locked(self) -> bool:
        self.discover()
        clip = self._candidate()
        if not clip:
            return False
        clip_id = int(clip["id"])
        try:
            token = self.vault.load()
            if not token:
                raise GraphAPIError("Connect the Facebook Page before publishing.", status=401)
            state = str(clip["state"])
            if state in {"queued", "retry_wait", "preparing"}:
                clip = self._prepare(clip)
                state = "ready"
            if state == "ready":
                with self.worker_lock(purpose='authorization', blocking=True) as acquired:
                    if not acquired or not self._can_send(clip_id) or token != self.vault.load():
                        return False
                    self._update_clip(clip_id, state="starting")
                    session = self.client.start_reel(token)
                self._update_clip(
                    clip_id,
                    state="initialized",
                    meta_video_id=str(session["video_id"]),
                    upload_url=str(session["upload_url"]),
                    progress=5,
                )
                with self._db() as database:
                    clip = database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
                state = "initialized"
            elif state == "starting":
                raise ValueError("Initialization was interrupted before its session ID was saved. Review Meta; another session will not be created.")
            if state == "uploading":
                status = self.client.reel_status(token, str(clip["meta_video_id"]))
                if self._phase(status, "uploading_phase") == "complete":
                    self._update_clip(clip_id, state="uploaded", progress=100)
                    state = "uploaded"
                else:
                    # A partial/unknown transfer must not create a new session.
                    # Reconcile until Meta confirms or ask for operator review.
                    if self._phase(status, "uploading_phase") == "error":
                        raise ValueError("Meta reports an upload error. Retry checks the same video ID; inspect it in Meta if the error persists.")
                    if int(clip["retry_count"]) >= 10:
                        raise ValueError("The interrupted transfer could not be confirmed. Review this video ID in Meta before retrying.")
                    self._update_clip(clip_id, next_attempt_at=int(self.now()) + 60, retry_count=int(clip["retry_count"]) + 1)
                    return True
            if state == "initialized":
                with self.worker_lock(purpose='authorization', blocking=True) as acquired:
                    if not acquired or not self._can_send(clip_id) or token != self.vault.load():
                        return False
                    self._update_clip(clip_id, state="uploading", finalization_authorized=1, progress=max(5, int(clip["progress"])))
                    self.client.upload_reel(
                        token, str(clip["upload_url"]), Path(str(clip["publication_path"])),
                        lambda progress: self._update_clip(clip_id, progress=progress),
                    )
                self._update_clip(clip_id, state="uploaded", progress=100)
                state = "uploaded"
            if state == "uploaded":
                if not self._can_send(clip_id):
                    return False
                upload_status = self.client.reel_status(token, str(clip["meta_video_id"]))
                upload_phase = self._phase(upload_status, "uploading_phase")
                processing_phase = self._phase(upload_status, "processing_phase")
                publishing_phase = self._phase(upload_status, "publishing_phase")
                if upload_phase == "error" or processing_phase == "error" or publishing_phase == "error":
                    raise ValueError("Meta reports a failure for this existing video. Review the session in Meta.")
                if upload_phase != "complete":
                    self._update_clip(clip_id, next_attempt_at=int(self.now()) + 60, retry_count=int(clip["retry_count"]) + 1)
                    return True
                if processing_phase != "not_started" or publishing_phase != "not_started":
                    # A previous finish may already have reached Meta. Never resend it.
                    self._update_clip(clip_id, state="publishing", last_error="Meta processing or publication has begun; reconciling the existing video without resending finish.")
                    state = "publishing"
                else:
                    state = "finalize"
            if state == "finalize":
                if not self._can_send(clip_id):
                    return False
                now = int(self.now())
                with self._db() as database:
                    recent = database.execute("SELECT publish_requested_at FROM publishing_clips WHERE publish_requested_at>? ORDER BY publish_requested_at", (now - 86400,)).fetchall()
                    last_published = database.execute("SELECT MAX(published_at) FROM publishing_clips WHERE state='published'").fetchone()[0]
                    interval = int(self._settings(database)['frequency_seconds'])
                if last_published and now < int(last_published) + interval:
                    self._update_clip(clip_id, next_attempt_at=int(last_published)+interval)
                    return False
                # Conservative local ceiling, independent of Meta's changing quota.
                if len(recent) >= 30:
                    self._update_clip(clip_id, next_attempt_at=int(recent[0][0]) + 86401)
                    return False
                with self.worker_lock(purpose='authorization', blocking=True) as acquired:
                    if not acquired or not self._can_send(clip_id) or token != self.vault.load():
                        return False
                    with self._db() as db:
                        clip = db.execute('SELECT * FROM publishing_clips WHERE id=?', (clip_id,)).fetchone()
                    description = self._caption(clip)
                    snapshot = clip['authorization_snapshot']
                    if clip['authorization_id'] is not None:
                        current_source = next(source for source in self.source_auth.list() if source['id']==clip['authorization_id'])
                        snapshot = json.dumps(current_source, sort_keys=True)
                    self._update_clip(clip_id, state="publishing", publish_requested_at=now, authorization_snapshot=snapshot)
                    finished = self.client.finish_reel(token, str(clip["meta_video_id"]), description)
                if finished.get("post_id"):
                    self._update_clip(clip_id, meta_post_id=str(finished["post_id"]))
                state = "publishing"
            if state == "publishing":
                status = self.client.reel_status(token, str(clip["meta_video_id"]))
                if self._published_confirmed(status):
                    current_path = Path(str(clip["publication_path"]))
                    published_path = self.published_dir / current_path.name
                    if current_path.exists() and current_path.parent in {self.queue_dir, self.failed_dir}:
                        shutil.move(str(current_path), published_path)
                    else:
                        published_path = current_path
                    now = int(self.now())
                    with self._db() as database:
                        saved = database.execute("SELECT meta_post_id FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
                        meta_id = str(status.get("post_id") or saved["meta_post_id"] or "")
                        database.execute(
                            """UPDATE publishing_clips SET state='published', publication_path=?, meta_post_id=?,
                               progress=100, manual_requested=0, last_error='', next_attempt_at=NULL,
                               published_at=?, updated_at=? WHERE id=?""",
                            (str(published_path), meta_id, now, now, clip_id),
                        )
                        settings = self._settings(database)
                        if settings["auto_enabled"]:
                            database.execute(
                                "UPDATE publishing_settings SET next_scheduled_at=?, updated_at=? WHERE id=1",
                                (now + int(settings["frequency_seconds"]), now),
                            )
                        if float(clip["segment_duration"]) >= 89.85 and clip["manual_requested"]:
                            database.execute("UPDATE publishing_settings SET reel_90_verified=1, reel_90_verified_version=? WHERE id=1", (GRAPH_API_VERSION,))
                        self._event(database, clip_id, "published", f"Meta confirmed publication as {meta_id}.")
                else:
                    if self._phase(status, "publishing_phase") == "error":
                        raise ValueError("Meta reports a publication error. Review the existing video ID; Retry only reconciles that session.")
                    self._update_clip(clip_id, next_attempt_at=int(self.now()) + 60, last_error="Meta is processing or publication is unconfirmed. The existing session will be checked again; no finish request is repeated.")
            return True
        except (GraphAPIError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            with self._db() as database:
                current = database.execute("SELECT * FROM publishing_clips WHERE id=?", (clip_id,)).fetchone()
            self._fail_clip(current or clip, error)
            return True


def run_publisher_forever(base: Path, interval: int = 10) -> None:
    service = PublishingService(base)
    while True:
        try:
            service.run_once()
        except Exception:  # Never emit arbitrary exception bodies or credentials.
            print("Facebook publisher paused this cycle after an internal error; check the dashboard.", flush=True)
        time.sleep(interval)
