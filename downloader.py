#!/usr/bin/env python3
"""Core download logic for the Thotsauce Downloader desktop app.

No account credentials are handled here. The app opens a normal Chrome/Edge
window once so the site can issue its short-lived access cookie, stores that
cookie locally, then downloads the selected HLS rendition and remuxes it to MP4.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urljoin, urlsplit

import requests

try:  # optional at import time; only needed for the one-time browser login
    import websocket
except Exception:  # pragma: no cover - handled when login is attempted
    websocket = None

APP_NAME = "ThotsauceDownloader"
API_ORIGIN = "https://thotsauce.ai"
API_HOST = "thotsauce.ai"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "*/*",
    "Origin": API_ORIGIN,
    "Referer": API_ORIGIN + "/",
}
SEGMENT_WORKERS = 8
_SESSION_LOCK = threading.RLock()
_ACTIVE_PROCESSES: set[subprocess.Popen] = set()
_ACTIVE_PROCESSES_LOCK = threading.Lock()
_CACHE_THREAD_LOCKS: dict[str, threading.Lock] = {}
_CACHE_THREAD_LOCKS_GUARD = threading.Lock()


class DownloadError(RuntimeError):
    """A user-presentable failure."""


class Cancelled(DownloadError):
    """The user cancelled an in-progress task."""


class SessionRequired(DownloadError):
    """A browser session is needed or has expired."""


StatusCb = Callable[[str], None] | None
ProgressCb = Callable[[int, int, int], None] | None


@dataclass
class VideoInfo:
    video_id: str
    title: str
    duration_s: int
    assets_version: str


@dataclass
class DownloadResult:
    path: Path
    title: str
    resolution: str
    duration_s: int
    size_bytes: int


# Paths and local session storage


def _config_root() -> Path:
    override = os.environ.get("THOTSAUCE_DATA_DIR")
    if override:
        root = Path(override)
    elif os.name == "nt":
        root = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def _cache_root() -> Path:
    override = os.environ.get("THOTSAUCE_CACHE_DIR")
    if override:
        root = Path(override)
    elif os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / APP_NAME / "cache"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Caches" / APP_NAME
    else:
        root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / APP_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def _session_file() -> Path:
    return _config_root() / "session.json"


def parse_video_id(value: str) -> str:
    """Accept a full /v/<id> URL or a bare video id."""
    value = (value or "").strip()
    if not value:
        raise DownloadError("Enter a video URL or video id.")
    match = re.search(r"/v/([A-Za-z0-9_-]{6,128})", value)
    candidate = match.group(1) if match else value
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,128}", candidate):
        raise DownloadError("That does not look like a thotsauce.ai video URL.")
    return candidate


def video_url(video_id: str) -> str:
    return f"{API_ORIGIN}/v/{video_id}"


def _write_json_atomic(path: Path, data: dict) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _set_session_cookie(session: requests.Session, cookie: str) -> None:
    # Scope the site cookie to thotsauce.ai so signed CDN requests never see it.
    session.cookies.set("ts_session", cookie, domain=API_HOST, path="/")


def make_session(cookie: str | None = None) -> requests.Session:
    session = requests.Session()
    session.headers.update(BASE_HEADERS)
    if cookie:
        _set_session_cookie(session, cookie)
    return session


def load_saved_cookie() -> str | None:
    env = os.environ.get("THOTSAUCE_SESSION")
    if env:
        return env.strip()
    try:
        data = json.loads(_session_file().read_text(encoding="utf-8"))
        value = data.get("ts_session")
        return value.strip() if isinstance(value, str) and value.strip() else None
    except Exception:
        return None


def save_cookie(cookie: str) -> None:
    path = _session_file()
    _write_json_atomic(path, {"ts_session": cookie})
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def clear_saved_cookie(expected: str | None = None) -> None:
    path = _session_file()
    try:
        if expected is not None:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("ts_session") != expected:
                return
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def session_status(cookie: str | None) -> str:
    """Return 'valid', 'invalid', or 'error' for a site session cookie."""
    if not cookie:
        return "invalid"
    try:
        response = make_session(cookie).get(API_ORIGIN + "/api/session/check", timeout=15)
    except requests.RequestException:
        return "error"
    if response.status_code == 200:
        try:
            return "valid" if response.json().get("valid") is True else "invalid"
        except ValueError:
            return "error"
    if response.status_code in (401, 403):
        return "invalid"
    return "error"


def check_session(cookie: str | None) -> bool:
    return session_status(cookie) == "valid"


# One-time browser login through Chrome DevTools Protocol


def _find_browser() -> Path:
    env_path = os.environ.get("THOTSAUCE_BROWSER")
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path))
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        candidates += [
            Path(local) / "Google/Chrome/Application/chrome.exe",
            Path(pf) / "Google/Chrome/Application/chrome.exe",
            Path(pf86) / "Google/Chrome/Application/chrome.exe",
            Path(pf86) / "Microsoft/Edge/Application/msedge.exe",
            Path(pf) / "Microsoft/Edge/Application/msedge.exe",
        ]
    elif sys.platform == "darwin":
        candidates += [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SessionRequired(
        "Chrome or Edge is required for the one-time security check, but neither was found."
    )


def _register_process(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES.add(proc)


def _unregister_process(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES.discard(proc)


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            result = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                creationflags=flags,
                timeout=15,
            )
            if result.returncode != 0 and proc.poll() is None:
                proc.kill()
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _terminate_active_processes() -> None:
    with _ACTIVE_PROCESSES_LOCK:
        processes = list(_ACTIVE_PROCESSES)
    for proc in processes:
        _kill_process_tree(proc)


atexit.register(_terminate_active_processes)


def login_with_browser(
    video_id: str,
    status_cb: StatusCb = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Open a real browser, wait for the site's session cookie, and save it."""
    if websocket is None:
        raise SessionRequired("The browser-login component is missing from this build.")
    browser = _find_browser()
    profile = Path(tempfile.mkdtemp(prefix="thotsauce-login-"))
    page_url = video_url(video_id)
    status = status_cb or (lambda _msg: None)
    proc: subprocess.Popen | None = None
    ws = None
    try:
        args = [
            str(browser),
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-popup-blocking",
            "--start-maximized",
            page_url,
        ]
        status("Opening Chrome/Edge for the website security check...")
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _register_process(proc)

        port_file = profile / "DevToolsActivePort"
        port = None
        deadline = time.time() + 30
        while time.time() < deadline:
            if cancel_event and cancel_event.is_set():
                raise Cancelled("Login cancelled.")
            if proc.poll() is not None:
                raise SessionRequired("The browser closed before the security check was completed.")
            if port_file.exists():
                try:
                    port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
                    break
                except Exception:
                    pass
            time.sleep(0.2)
        if not port:
            raise SessionRequired("The browser did not start its debugging port in time.")

        targets = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=5).json()
        page = next(
            (t for t in targets if t.get("type") == "page" and "thotsauce.ai" in t.get("url", "")),
            None,
        ) or next((t for t in targets if t.get("type") == "page"), None)
        if not page or not page.get("webSocketDebuggerUrl"):
            raise SessionRequired("Could not connect to the browser tab.")

        ws = websocket.create_connection(
            page["webSocketDebuggerUrl"], timeout=10, origin="http://127.0.0.1"
        )
        request_id = 0

        def get_cookies() -> list[dict]:
            nonlocal request_id
            request_id += 1
            ws.send(
                json.dumps(
                    {
                        "id": request_id,
                        "method": "Network.getCookies",
                        "params": {"urls": [page_url, API_ORIGIN + "/"]},
                    }
                )
            )
            while True:
                message = json.loads(ws.recv())
                if message.get("id") == request_id:
                    return message.get("result", {}).get("cookies", [])
                if "id" not in message:
                    continue

        status("Complete the security check in the browser window. Waiting for access...")
        cookie: str | None = None
        deadline = time.time() + 180
        while time.time() < deadline:
            if cancel_event and cancel_event.is_set():
                raise Cancelled("Login cancelled.")
            if proc.poll() is not None:
                raise SessionRequired("The browser was closed before the security check finished.")
            try:
                cookies = get_cookies()
            except Exception:
                time.sleep(1)
                continue
            found = next((c for c in cookies if c.get("name") == "ts_session"), None)
            if found and found.get("value") and session_status(found["value"]) == "valid":
                cookie = found["value"]
                break
            time.sleep(1.5)
        if not cookie:
            raise SessionRequired(
                "Timed out waiting for the security check. Run the download again and finish the "
                "check in the browser window."
            )
        save_cookie(cookie)
        status("Access confirmed. Starting the download...")
        return cookie
    except (Cancelled, SessionRequired, DownloadError):
        raise
    except Exception as exc:  # noqa: BLE001 - convert browser/CDP errors to a clear message
        raise SessionRequired(f"Browser login failed: {exc}") from exc
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if proc is not None:
            _kill_process_tree(proc)
            _unregister_process(proc)
            time.sleep(0.7)
        shutil.rmtree(profile, ignore_errors=True)


def ensure_session(
    video_id: str,
    force_login: bool = False,
    status_cb: StatusCb = None,
    cancel_event: threading.Event | None = None,
) -> str:
    # Only one browser login can run at a time. Other queued downloads wait here
    # and then reuse the saved cookie instead of opening a second browser window.
    while not _SESSION_LOCK.acquire(timeout=0.25):
        if cancel_event and cancel_event.is_set():
            raise Cancelled("Download cancelled.")
    try:
        if cancel_event and cancel_event.is_set():
            raise Cancelled("Download cancelled.")
        if not force_login:
            cookie = load_saved_cookie()
            if cookie:
                state = session_status(cookie)
                if state == "error":
                    time.sleep(1)
                    if cancel_event and cancel_event.is_set():
                        raise Cancelled("Download cancelled.")
                    state = session_status(cookie)
                if state == "valid":
                    if status_cb:
                        status_cb("Saved browser session is still valid.")
                    return cookie
                if state == "error":
                    raise DownloadError(
                        "Could not verify the saved session because thotsauce.ai could not be reached."
                    )
        return login_with_browser(video_id, status_cb=status_cb, cancel_event=cancel_event)
    finally:
        _SESSION_LOCK.release()


# Metadata and HLS playback token handling


def fetch_metadata(video_id: str) -> VideoInfo:
    try:
        response = requests.get(
            API_ORIGIN + "/api/videos/metadata",
            params={"ids": video_id},
            headers=BASE_HEADERS,
            timeout=30,
        )
        response.raise_for_status()
        rows = response.json().get("results") or []
        row = next((r for r in rows if r.get("video_id") == video_id), None)
        if row:
            return VideoInfo(
                video_id=video_id,
                title=str(row.get("title") or video_id),
                duration_s=int(row.get("duration_s") or 0),
                assets_version=str(row.get("assets_version") or "1.0"),
            )
    except Exception as exc:
        raise DownloadError(f"Could not read the video details: {exc}") from exc
    raise DownloadError("The video was not found or is unavailable.")


def _parse_master(text: str, master_url: str) -> list[dict]:
    lines = [line.strip() for line in text.splitlines()]
    variants: list[dict] = []
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        if index + 1 >= len(lines):
            continue
        uri = lines[index + 1]
        if not uri or uri.startswith("#"):
            continue
        resolution = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        bandwidth = re.search(r"(?:^|,)BANDWIDTH=(\d+)", line)
        if not resolution:
            continue
        variants.append(
            {
                "width": int(resolution.group(1)),
                "height": int(resolution.group(2)),
                "bandwidth": int(bandwidth.group(1)) if bandwidth else 0,
                "url": urljoin(master_url, uri),
            }
        )
    return variants


def choose_variant(variants: list[dict], quality: str) -> dict:
    if not variants:
        raise DownloadError("The playback list contained no video rendition.")
    if quality == "small":
        eligible = [v for v in variants if v["height"] <= 360]
        if eligible:
            return max(eligible, key=lambda v: (v["height"], v["bandwidth"]))
        return min(variants, key=lambda v: (v["height"], v["bandwidth"]))
    eligible = [v for v in variants if v["height"] <= 720]
    if eligible:
        return max(eligible, key=lambda v: (v["height"], v["bandwidth"]))
    return max(variants, key=lambda v: (v["height"], v["bandwidth"]))


def _parse_media(text: str) -> tuple[str | None, list[str]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    init: str | None = None
    media: list[str] = []
    for line in lines:
        map_match = re.match(r'#EXT-X-MAP:URI="([^"]+)"', line)
        if map_match:
            init = map_match.group(1)
        elif not line.startswith("#"):
            media.append(line)
    return init, media


def _playlist_keys(items: list[tuple[str, str]]) -> list[str]:
    # Segment query strings can rotate with each short-lived token. Compare and
    # cache by the stable path portion so a token refresh does not look like a
    # different video.
    return [urlsplit(uri).path for uri, _local in items]


class Playback:
    """Fetches signed playback playlists and refreshes them before expiry."""

    def __init__(
        self,
        video_id: str,
        assets_version: str,
        quality: str,
        api: requests.Session,
        cancel_check: Callable[[], None] | None = None,
        cookie: str | None = None,
        media_session: requests.Session | None = None,
    ):
        self.video_id = video_id
        self.assets_version = assets_version
        self.quality = quality
        self.api = api
        self.cookie = cookie
        # Signed playlists and segments do not need the site session cookie.
        self.media = media_session or make_session()
        self.lock = threading.RLock()
        self.generation = 0
        self.expires_at = 0.0
        self.last_refresh = 0.0
        self.variant_url = ""
        self.items: list[tuple[str, str]] = []  # (relative URI, local file name)
        self.uri_by_name: dict[str, str] = {}
        self.playlist_keys: list[str] = []
        self.width = 0
        self.height = 0
        self.resolution = ""
        self._cancel_check = cancel_check or (lambda: None)

    def _check_cancel(self) -> None:
        self._cancel_check()

    def _wait(self, delay: float) -> None:
        deadline = time.monotonic() + delay
        while True:
            self._check_cancel()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.2, remaining))

    def _request_token(self) -> dict:
        payload = {
            "videoId": self.video_id,
            "assetsVersion": self.assets_version,
            "mode": "site1",
            "requestId": str(uuid.uuid4()),
            "preference": "h264",
            "capabilitiesKnown": False,
            "supportedConfigurations": [],
            "throughputBps": 0,
            "bufferSeconds": 0,
            "position": 0,
            "excludeNodes": [],
        }
        headers = {
            **BASE_HEADERS,
            "Referer": video_url(self.video_id),
            "Content-Type": "application/json",
        }
        last_error: Exception | None = None
        for attempt in range(4):
            self._check_cancel()
            try:
                response = self.api.post(
                    API_ORIGIN + "/api/stream-token",
                    headers=headers,
                    json=payload,
                    timeout=30,
                )
                if response.status_code == 200:
                    return response.json()
                if response.status_code == 419:
                    clear_saved_cookie(self.cookie)
                    raise SessionRequired(
                        "The site session expired. Click Retry to sign in again."
                    )
                if response.status_code in (429, 500, 502, 503, 504):
                    last_error = DownloadError(f"Playback service returned HTTP {response.status_code}.")
                    if attempt < 3:
                        self._wait(2 + attempt * 2)
                    continue
                raise DownloadError(
                    f"Playback request failed (HTTP {response.status_code}): "
                    f"{response.text[:220]}"
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 3:
                    self._wait(1.5 + attempt * 2)
        raise DownloadError(f"Could not request the playback link: {last_error}")

    def _load_playlists(self, master_url: str) -> tuple[dict, list[tuple[str, str]]]:
        response = self.media.get(master_url, timeout=30)
        response.raise_for_status()
        variants = _parse_master(response.text, master_url)
        chosen = choose_variant(variants, self.quality)
        response = self.media.get(chosen["url"], timeout=30)
        response.raise_for_status()
        init, media = _parse_media(response.text)
        if not media:
            raise DownloadError("The video playlist did not contain any segments.")
        relative = ([init] if init else []) + media
        items: list[tuple[str, str]] = []
        for index, uri in enumerate(relative):
            if index == 0 and init:
                local_name = "init.mp4"
            else:
                local_name = f"seg_{index - (1 if init else 0):06d}.m4s"
            items.append((uri, local_name))
        return chosen, items

    def _refresh_locked(self, force: bool = False, stale_generation: int | None = None) -> None:
        self._check_cancel()
        now = time.time()
        if stale_generation is not None:
            if self.generation != stale_generation:
                return
        elif self.items and now < self.expires_at - 35:
            return
        if force and now - self.last_refresh < 4:
            return
        last_error: Exception | None = None
        for attempt in range(3):
            self._check_cancel()
            try:
                data = self._request_token()
                chosen, items = self._load_playlists(data["url"])
                keys = _playlist_keys(items)
                if self.playlist_keys and keys != self.playlist_keys:
                    raise DownloadError("The video playlist changed during the download.")
                self.variant_url = chosen["url"]
                self.width = chosen["width"]
                self.height = chosen["height"]
                self.resolution = f"{self.height}p"
                self.items = items
                self.uri_by_name = {local: uri for uri, local in items}
                self.playlist_keys = keys
                self.expires_at = float(data.get("expires_at") or (time.time() + 240))
                self.last_refresh = time.time()
                self.generation += 1
                return
            except (Cancelled, SessionRequired):
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < 2:
                    self._wait(1 + attempt * 2)
        raise DownloadError(f"Could not load the playback playlist: {last_error}")

    def refresh(self, force: bool = False, stale_generation: int | None = None) -> None:
        with self.lock:
            self._refresh_locked(force=force, stale_generation=stale_generation)

    def prepare(self) -> None:
        with self.lock:
            self._refresh_locked()
            if not self.items:
                raise DownloadError("The playback playlist is empty.")

    def fetch(self, local_name: str, session: requests.Session) -> bytes:
        for attempt in range(6):
            self._check_cancel()
            with self.lock:
                self._refresh_locked()
                generation = self.generation
                relative_uri = self.uri_by_name.get(local_name)
                if relative_uri is None:
                    raise DownloadError("The video playlist changed while downloading.")
                url = urljoin(self.variant_url, relative_uri)
            self._check_cancel()
            try:
                response = session.get(url, timeout=45)
            except requests.RequestException as exc:
                if attempt == 5:
                    raise DownloadError(f"Network error while downloading a segment: {exc}") from exc
                self._wait(1 + attempt)
                continue
            if response.status_code == 200:
                if response.content:
                    return response.content
                if attempt == 5:
                    raise DownloadError("The server returned an empty video segment.")
                self._wait(1 + attempt)
                continue
            if response.status_code in (401, 403, 419):
                if attempt == 5:
                    raise DownloadError(
                        f"Segment download was rejected after refreshing (HTTP {response.status_code})."
                    )
                self.refresh(force=True, stale_generation=generation)
                self._wait(0.8)
                continue
            if response.status_code in (429, 500, 502, 503, 504):
                if attempt == 5:
                    raise DownloadError(
                        f"Segment download failed after several attempts (HTTP {response.status_code})."
                    )
                self._wait(min(10, 1 + attempt * 2))
                continue
            raise DownloadError(f"Segment download failed (HTTP {response.status_code}).")
        raise DownloadError("A video segment could not be downloaded after several attempts.")


# File naming and final MP4 assembly


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > 90:
        cleaned = cleaned[:90].rstrip(" .")
    return cleaned or "video"


def _reserve_unique_path(path: Path) -> Path:
    """Atomically reserve a non-existing output filename."""
    index = 1
    while True:
        candidate = path if index == 1 else path.with_name(f"{path.stem} ({index}){path.suffix}")
        try:
            descriptor = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            index += 1
            continue
        os.close(descriptor)
        return candidate


def _cache_fingerprint(
    assets_version: str,
    width: int,
    height: int,
    items: list[tuple[str, str]],
) -> str:
    parts = [assets_version, f"{width}x{height}", *_playlist_keys(items)]
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return digest[:16]


def _try_file_lock(handle) -> bool:
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_file(handle) -> None:
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def _cache_work_lock(
    work_dir: Path,
    cancel_event: threading.Event | None = None,
    status_cb: StatusCb = None,
):
    key = hashlib.sha256(os.path.normcase(os.path.abspath(work_dir)).encode("utf-8")).hexdigest()
    with _CACHE_THREAD_LOCKS_GUARD:
        thread_lock = _CACHE_THREAD_LOCKS.setdefault(key, threading.Lock())

    while not thread_lock.acquire(timeout=0.2):
        if cancel_event and cancel_event.is_set():
            raise Cancelled("Download cancelled.")
    handle = None
    file_locked = False
    try:
        lock_dir = _cache_root() / ".locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        handle = (lock_dir / f"{key}.lock").open("a+b")
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        waited = False
        while not _try_file_lock(handle):
            if cancel_event and cancel_event.is_set():
                raise Cancelled("Download cancelled.")
            if not waited and status_cb:
                status_cb("Waiting for another download of this video...")
            waited = True
            time.sleep(0.2)
        file_locked = True
        yield
    finally:
        if handle is not None:
            if file_locked:
                _unlock_file(handle)
            handle.close()
        thread_lock.release()


def find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = []
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates += [
            local / "Microsoft/WinGet/Links/ffmpeg.exe",
            Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
            Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _concat_parts(parts: Iterable[Path], target: Path, cancel_check: Callable[[], None]) -> None:
    with target.open("wb") as out:
        for part in parts:
            with part.open("rb") as source:
                while True:
                    cancel_check()
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)


def _remux(
    raw: Path,
    target: Path,
    ffmpeg: str | None,
    cancel_check: Callable[[], None],
) -> str | None:
    """Return a warning string when FFmpeg is unavailable."""
    if not ffmpeg:
        cancel_check()
        shutil.move(str(raw), str(target))
        if not target.exists() or target.stat().st_size == 0:
            target.unlink(missing_ok=True)
            raise DownloadError("The concatenated video was empty.")
        return "FFmpeg was not found; saved the concatenated stream directly (seek/playback may vary)."

    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(raw),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(target),
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process: subprocess.Popen | None = None
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        _register_process(process)
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                cancel_check()
        if process.returncode != 0 or not target.exists() or target.stat().st_size == 0:
            detail = (stderr or stdout or "").strip()[-500:]
            raise DownloadError(f"FFmpeg could not finalize the MP4: {detail or 'unknown error'}")
        return None
    except BaseException:
        if process is not None and process.poll() is None:
            _kill_process_tree(process)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        target.unlink(missing_ok=True)
        raise
    finally:
        if process is not None:
            _unregister_process(process)


# Public download entry point


def download_video(
    url_or_id: str,
    output_dir: str | Path,
    quality: str = "best",
    status_cb: StatusCb = None,
    progress_cb: ProgressCb = None,
    cancel_event: threading.Event | None = None,
    cookie: str | None = None,
) -> DownloadResult:
    """Download one video. Progress callback receives (done, total, bytes_done)."""
    status = status_cb or (lambda _msg: None)
    progress = progress_cb or (lambda _done, _total, _bytes: None)
    video_id = parse_video_id(url_or_id)
    output_dir = Path(output_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    stop_event = threading.Event()

    def check_cancel() -> None:
        if (cancel_event and cancel_event.is_set()) or stop_event.is_set():
            stop_event.set()
            raise Cancelled("Download cancelled.")

    check_cancel()
    if cookie:
        state = session_status(cookie)
        if state == "error":
            raise DownloadError("Could not verify the saved session because thotsauce.ai could not be reached.")
        if state == "invalid":
            cookie = ensure_session(video_id, status_cb=status, cancel_event=cancel_event)
    else:
        cookie = ensure_session(video_id, status_cb=status, cancel_event=cancel_event)
    check_cancel()

    info = fetch_metadata(video_id)
    status(f"Found: {info.title}")
    api = make_session(cookie)
    playback = Playback(
        video_id,
        info.assets_version,
        quality,
        api,
        cancel_check=check_cancel,
        cookie=cookie,
    )
    status("Requesting the playback link...")
    playback.prepare()
    check_cancel()
    parts = playback.items
    status(
        f"Selected {playback.width}x{playback.height}. "
        f"Downloading {len(parts) - (1 if parts and parts[0][1] == 'init.mp4' else 0)} segments..."
    )

    cache_key = _cache_fingerprint(info.assets_version, playback.width, playback.height, parts)
    work_dir = _cache_root() / video_id / f"{playback.width}x{playback.height}" / cache_key
    with _cache_work_lock(work_dir, cancel_event=cancel_event, status_cb=status):
        check_cancel()
        parts_dir = work_dir / "parts"
        parts_dir.mkdir(parents=True, exist_ok=True)
        thread_state = threading.local()

        def worker(local_name: str) -> int:
            check_cancel()
            destination = parts_dir / local_name
            if destination.exists() and destination.stat().st_size > 0:
                return destination.stat().st_size
            session = getattr(thread_state, "session", None)
            if session is None:
                session = make_session()
                thread_state.session = session
            content = playback.fetch(local_name, session)
            check_cancel()
            temporary = parts_dir / f"{local_name}.{uuid.uuid4().hex}.part"
            temporary.write_bytes(content)
            os.replace(temporary, destination)
            return len(content)

        total = len(parts)
        done = 0
        total_bytes = 0
        last_report = 0.0
        pool = ThreadPoolExecutor(max_workers=SEGMENT_WORKERS)
        try:
            futures = {pool.submit(worker, local) for _uri, local in parts}
            pending = set(futures)
            while pending:
                check_cancel()
                finished, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in finished:
                    try:
                        size = future.result()
                    except BaseException:
                        stop_event.set()
                        raise
                    done += 1
                    total_bytes += size
                    now = time.time()
                    if now - last_report >= 0.25 or done == total:
                        last_report = now
                        progress(done, total, total_bytes)
            pool.shutdown(wait=True)
        except BaseException:
            stop_event.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise

        check_cancel()
        status("Merging segments...")
        raw = work_dir / "raw.mp4"
        _concat_parts([parts_dir / local for _uri, local in parts], raw, check_cancel)
        label = f"{playback.height}p"
        desired = output_dir / f"{sanitize_filename(info.title)} [{label}].mp4"
        temporary_target = output_dir / f".thotsauce-{uuid.uuid4().hex}.mp4"
        reserved_target: Path | None = None
        try:
            status("Finalizing MP4...")
            warning = _remux(raw, temporary_target, find_ffmpeg(), check_cancel)
            if warning:
                status(warning)
            check_cancel()
            reserved_target = _reserve_unique_path(desired)
            try:
                os.replace(temporary_target, reserved_target)
            except BaseException:
                reserved_target.unlink(missing_ok=True)
                raise
        except BaseException:
            temporary_target.unlink(missing_ok=True)
            raise

        size = reserved_target.stat().st_size
        if size == 0:
            reserved_target.unlink(missing_ok=True)
            raise DownloadError("The saved video was empty.")
        shutil.rmtree(work_dir, ignore_errors=True)
        status(f"Saved: {reserved_target}")
        return DownloadResult(
            path=reserved_target,
            title=info.title,
            resolution=playback.resolution or label,
            duration_s=info.duration_s,
            size_bytes=size,
        )
