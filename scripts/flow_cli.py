# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pillow>=11.0.0",
# ]
# ///

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import pond_backend  # noqa: E402

FLOW_URL = "https://flow.google.com"
DEFAULT_HOME = Path.home() / ".google-flow"
DEFAULT_CDP_PORT = 9222
BROWSE_TASK_NAME = "OpenCodeBrowseRelay"
BROWSE_SESSION_NAME = "google-flow"

ASPECT_CHOICES = (
    "8:1",
    "4:1",
    "21:9",
    "16:9",
    "3:2",
    "4:3",
    "5:4",
    "1:8",
    "1:4",
    "9:16",
    "2:3",
    "3:4",
    "4:5",
    "1:1",
)
ASPECT_ICON_MAP = {
    "16:9": "crop_16_9",
    "4:3": "crop_landscape",
    "1:1": "crop_square",
    "3:4": "crop_portrait",
    "9:16": "crop_9_16",
}
THINKING_MAP = {"low": "Low", "medium": "Medium", "high": "High"}
DEFAULT_IMAGE_MODEL = "3"
DEFAULT_VIDEO_MODEL = "omni-1.2"
MODEL_MAP = {
    "3": "Nano Banana 3",
    "nb3": "Nano Banana 3",
    "nano-banana-3": "Nano Banana 3",
    "latest": "Nano Banana 3",
}
VIDEO_MODEL_MAP = {
    "omni": "Omni 1.2 Flash",
    "omni-1.2": "Omni 1.2 Flash",
    "omni-1.2-flash": "Omni 1.2 Flash",
    "latest": "Omni 1.2 Flash",
}
_LEGACY_IMAGE_MODEL_RE = re.compile(
    r"^(?:2(?:\.\d+)?|2-lite|nb2(?:\.\d+|-lite)?|lite|pro|imagen(?:\s*\d.*)?|"
    r"nano[\s-]*banana[\s-]*(?:pro|2(?:\.\d+)?(?:\s*lite)?|1(?:\.\d+)?))$",
    re.IGNORECASE,
)
_LEGACY_VIDEO_MODEL_RE = re.compile(
    r"^(?:omni[\s-]*1\.[01](?:[\s-]*flash)?|veo(?:[\s-]*[123](?:\.\d+)?)?(?:[\s-]*(?:lite|fast|quality))?)$",
    re.IGNORECASE,
)
QUALITY_MENU_MAP = {"1k": "1K", "2k": "2K", "4k": "4K", "8k": "8K"}
IMAGE_QUALITY_CHOICES = ("1k", "2k", "4k", "8k")
EDIT_ASPECT_CHOICES = ("original", *ASPECT_CHOICES)
VIDEO_ASPECT_CHOICES = ("16:9", "9:16")
VIDEO_RESOLUTION_CHOICES = ("360p", "720p")
VIDEO_DOWNLOAD_CHOICES = ("gif", "360p", "720p", "1080p", "4k")
MAX_IMAGE_REFS = 14
_ALPHA_OUTPUT_EXTS = {".png", ".webp"}


@dataclass(frozen=True)
class FlowConfig:
    home_dir: Path
    profile_dir: Path
    state_file: Path
    cdp_port: int
    chrome_exe: Path


def _chrome_candidates_for_os(*, os_name: str | None = None, platform_name: str | None = None) -> list[Path]:
    eff_os = os_name or os.name
    eff_plat = platform_name or sys.platform
    if eff_os == "nt":
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        return [
            Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe"
            for r in roots
            if r
        ]
    if eff_plat == "darwin":
        return [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
        ]
    candidates: list[Path] = []
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    return candidates


def find_chrome_executable() -> Path:
    """Locate the installed Google Chrome binary across Windows, macOS, and Linux."""
    override = os.environ.get("FLOW_CHROME_PATH", "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return path
        raise FileNotFoundError(f"FLOW_CHROME_PATH does not exist: {path}")

    for candidate in _chrome_candidates_for_os():
        if candidate.is_file():
            return candidate
    if os.name == "nt":
        found = shutil.which("chrome")
        if found:
            return Path(found)
    raise FileNotFoundError("Google Chrome executable not found; set FLOW_CHROME_PATH to override.")


def find_browse_executable() -> Path | None:
    """Locate the OpenCode Browse CLI binary if installed."""
    override = os.environ.get("BROWSE_BIN", "").strip()
    if override:
        path = Path(override).expanduser()
        return path if path.is_file() else None

    found = shutil.which("browse")
    if found:
        return Path(found)

    exe_name = "browse.exe" if os.name == "nt" else "browse"
    default_bin = Path.home() / ".local" / "bin" / exe_name
    return default_bin if default_bin.is_file() else None


def load_config(
    profile_dir: str | None = None,
    cdp_port: int | None = None,
    require_chrome: bool = False,
) -> FlowConfig:
    """Resolve Google Flow CLI paths and runtime settings."""
    home = Path(os.environ.get("FLOW_HOME", str(DEFAULT_HOME))).expanduser()
    resolved_profile = (
        Path(profile_dir).expanduser()
        if profile_dir
        else Path(os.environ.get("FLOW_PROFILE_DIR", str(home / "chrome-profile"))).expanduser()
    )
    resolved_port = cdp_port if cdp_port is not None else int(os.environ.get("FLOW_CDP_PORT", DEFAULT_CDP_PORT))
    default_chrome_name = "chrome.exe" if os.name == "nt" else "google-chrome"
    chrome_exe = find_chrome_executable() if require_chrome else Path(default_chrome_name)
    return FlowConfig(
        home_dir=home,
        profile_dir=resolved_profile,
        state_file=home / "state.json",
        cdp_port=resolved_port,
        chrome_exe=chrome_exe,
    )


def extract_url_authuser(url: str) -> int | None:
    """Return the Google multi-account /u/<N>/ slot parsed from a Flow URL, or None."""
    m = re.search(r"flow\.google\.com/u/(\d+)(?:/|$)", (url or "").lower())
    return int(m.group(1)) if m else None


def load_saved_authuser(state_file: Path) -> int | None:
    """Read persisted default Google multi-account /u/<N>/ slot from state.json."""
    if not state_file.is_file():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        val = data.get("defaultAuthuser")
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    except (OSError, json.JSONDecodeError):
        return None
    return None


def save_default_authuser(state_file: Path, authuser: int | None) -> None:
    """Persist or clear the default Google multi-account /u/<N>/ slot in state.json."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if state_file.is_file():
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
    if authuser is None:
        data.pop("defaultAuthuser", None)
    else:
        if isinstance(authuser, bool) or authuser < 0:
            raise RuntimeError("--authuser 必须是非负整数（如 0、1、2）。")
        data["defaultAuthuser"] = int(authuser)
    state_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_authuser(explicit: int | None, state_file: Path | None = None) -> int | None:
    if explicit is not None:
        if explicit < 0:
            raise RuntimeError("--authuser 必须是非负整数（如 0、1、2）。")
        return explicit
    raw = os.environ.get("FLOW_AUTHUSER", "").strip()
    if raw.isdigit():
        return int(raw)
    if state_file is not None:
        return load_saved_authuser(state_file)
    return None


def build_flow_home_url(authuser: int | None) -> str:
    if authuser is None:
        return FLOW_URL
    return f"{FLOW_URL}/u/{authuser}/"


def validate_flow_url(url: str | None, *, flag_name: str, require_segment: str | None = None) -> str | None:
    """Validate user-supplied Flow URLs strictly against https://flow.google.com to block SSRF/typos."""
    if url is None:
        return None
    text = url.strip()
    if not text:
        raise RuntimeError(f"INVALID_FLOW_URL: {flag_name} 不能为空。")
    if not re.match(r"^https://flow\.google\.com(?:/|$)", text, flags=re.IGNORECASE):
        raise RuntimeError(
            f"INVALID_FLOW_URL: {flag_name} 必须是 https://flow.google.com/... 地址（收到: {text[:120]}）。"
        )
    if require_segment and require_segment.lower() not in text.lower():
        raise RuntimeError(
            f"INVALID_FLOW_URL: {flag_name} 必须包含 '{require_segment}' 路径段（收到: {text[:120]}）。"
        )
    return text


def validate_positive_bounds(
    *,
    timeout: int | None = None,
    max_credits: int | None = None,
    duration: int | None = None,
    limit: int | None = None,
    out_arg: str | None = None,
) -> None:
    """Fail fast in <1ms on invalid CLI bounds before touching Chrome or submitting a Flow job."""
    if out_arg is not None and not str(out_arg).strip():
        raise RuntimeError("--out 输出路径不能为空。")
    if timeout is not None and (isinstance(timeout, bool) or timeout < 5):
        raise RuntimeError(f"INVALID_ARGUMENT: --timeout 必须 >= 5 秒（收到: {timeout}），防止提交后立即超时。")
    if max_credits is not None and (isinstance(max_credits, bool) or max_credits < 0):
        raise RuntimeError(f"INVALID_ARGUMENT: --max-credits 必须是非负整数（收到: {max_credits}）。")
    if duration is not None and (isinstance(duration, bool) or not (1 <= duration <= 60)):
        raise RuntimeError(f"INVALID_ARGUMENT: --duration 必须在 1..60 秒范围内（收到: {duration}）。")
    if limit is not None and (isinstance(limit, bool) or not (1 <= limit <= 2000)):
        raise RuntimeError(f"INVALID_ARGUMENT: --limit 必须在 1..2000 范围内（收到: {limit}）。")


def normalize_project_root_url(url: str) -> str:
    """Strip subroutes like /tools, /trash, or /edit/<id> from a Flow project URL."""
    text = (url or "").strip()
    m = re.match(r"^(https?://flow\.google\.com/(?:u/\d+/)?project/[^/?#]+)", text, flags=re.IGNORECASE)
    return m.group(1) if m else text


def load_saved_project_url(state_file: Path, authuser: int | None = None) -> str | None:
    """Read the persisted reusable Flow project URL from state.json, scoped by authuser when set."""
    if not state_file.is_file():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        by_user = data.get("projectsByUser")
        if authuser is not None:
            if isinstance(by_user, dict):
                scoped = normalize_project_root_url(str(by_user.get(str(authuser), "")).strip())
                if "/project/" in scoped:
                    return scoped
            if authuser == 0:
                legacy = normalize_project_root_url(str(data.get("defaultProjectUrl", "")).strip())
                if "/project/" in legacy and extract_url_authuser(legacy) in (None, 0):
                    return legacy
            return None
        url = normalize_project_root_url(str(data.get("defaultProjectUrl", "")).strip())
        return url if "/project/" in url else None
    except (OSError, json.JSONDecodeError):
        return None


def save_project_url(state_file: Path, project_url: str, authuser: int | None = None) -> None:
    """Persist the reusable Flow project root URL to state.json (scoped per Google /u/N/ slot)."""
    project_url = normalize_project_root_url(project_url)
    if "/project/" not in project_url:
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if state_file.is_file():
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
    slot = authuser if authuser is not None else extract_url_authuser(project_url)
    normalized_url = project_url
    if slot is not None and extract_url_authuser(project_url) is None:
        normalized_url = re.sub(
            r"^(https?://flow\.google\.com)/",
            rf"\1/u/{slot}/",
            project_url,
            count=1,
            flags=re.IGNORECASE,
        )
    if slot is not None:
        by_user = data.get("projectsByUser")
        if not isinstance(by_user, dict):
            by_user = {}
        by_user[str(slot)] = normalized_url
        data["projectsByUser"] = by_user
    if authuser is None or slot == 0:
        data["defaultProjectUrl"] = project_url
    state_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def is_tcp_listening(port: int, timeout: float = 0.3) -> bool:
    """Return True if localhost port accepts a TCP connection."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def is_cdp_available(port: int, timeout: float = 0.8) -> bool:
    """Return True if a Chrome DevTools HTTP endpoint is reachable on localhost."""
    url = f"http://127.0.0.1:{port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def get_daily_chrome_user_data_dir(
    *, os_name: str | None = None, platform_name: str | None = None
) -> Path | None:
    """Return the platform default Chrome User Data directory."""
    eff_os = os_name or os.name
    eff_plat = platform_name or sys.platform
    if eff_os == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if not local_app_data:
            return None
        return Path(local_app_data) / "Google" / "Chrome" / "User Data"
    if eff_plat == "darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
    return base / "google-chrome"


def read_daily_devtools_port(user_data_dir: Path | None = None) -> int | None:
    """Return the active debugging port from Chrome's DevToolsActivePort file, if alive."""
    target_dir = user_data_dir if user_data_dir is not None else get_daily_chrome_user_data_dir()
    if target_dir is None:
        return None

    port_file = target_dir / "DevToolsActivePort"
    if not port_file.is_file():
        return None

    try:
        lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        port = int(lines[0].strip())
    except (OSError, IndexError, ValueError):
        return None

    if not (1 <= port <= 65535):
        return None
    return port if is_tcp_listening(port) else None


def _run_browse_status_once(browse_exe: Path) -> dict[str, Any] | None:
    try:
        res = subprocess.run(
            [str(browse_exe), "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    raw = (res.stdout or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def get_browse_status(browse_exe: Path | None, auto_wake: bool = True) -> dict[str, Any] | None:
    """Query browse relay/extension status, optionally waking the Windows Scheduled Task relay."""
    if browse_exe is None or not browse_exe.is_file():
        return None

    status = _run_browse_status_once(browse_exe)
    if status and status.get("relay", {}).get("running") and (status.get("extension") or {}).get("connected"):
        return status

    if not auto_wake:
        return status

    if not (status and status.get("relay", {}).get("running")):
        if os.name != "nt" or not shutil.which("schtasks"):
            return status
        try:
            subprocess.run(
                ["schtasks", "/Run", "/TN", BROWSE_TASK_NAME],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired):
            return status

    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        time.sleep(0.5)
        status = _run_browse_status_once(browse_exe)
        if status and status.get("relay", {}).get("running") and (status.get("extension") or {}).get("connected"):
            return status
    return status


def is_browse_connected(status: dict[str, Any] | None) -> bool:
    """Return True if browse relay is running and at least one Chrome extension is paired & connected."""
    if not status:
        return False
    return bool(status.get("relay", {}).get("running")) and bool((status.get("extension") or {}).get("connected"))


def ensure_browse_session(browse_exe: Path, status: dict[str, Any] | None, session_name: str) -> None:
    """Ensure the persistent warm browse session exists before executing against it."""
    existing = {s.get("id") for s in (status or {}).get("sessions") or [] if isinstance(s, dict)}
    if session_name in existing:
        return
    subprocess.run(
        [str(browse_exe), "session", "new", session_name],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )


def reset_browse_session(browse_exe: Path, session_name: str) -> None:
    """Reset a warm browse session after an unrecoverable tab state."""
    subprocess.run(
        [str(browse_exe), "session", "reset", session_name],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )


def classify_page_state(url: str, body_text: str) -> dict[str, Any]:
    """Determine whether Google Flow is signed in or blocked on auth/landing."""
    lowered_url = (url or "").lower()
    text = (body_text or "").strip()

    if "accounts.google.com" in lowered_url:
        return {"authenticated": False, "state": "auth_required", "url": url}

    if "flow.google.com" not in lowered_url:
        return {"authenticated": False, "state": "unexpected_origin", "url": url}

    if "/unsupported-country" in lowered_url:
        return {"authenticated": False, "state": "unsupported_country", "url": url}

    if "/about" in lowered_url:
        return {"authenticated": False, "state": "about_landing", "url": url}

    unauth_markers = ("使用 Google Flow 创建", "Create with Flow", "试用 Google Flow")
    if any(marker in text for marker in unauth_markers) and len(text) < 2500:
        return {"authenticated": False, "state": "about_landing", "url": url}

    return {"authenticated": True, "state": "workspace", "url": url}


def resolve_model_label(model_arg: str | None) -> str | None:
    """Normalize CLI image model shorthand into the active UI label, rejecting legacy models."""
    if not model_arg:
        return None
    raw = model_arg.strip()
    key = raw.lower()
    if key in ("current", "keep", "auto"):
        return None
    if key in MODEL_MAP:
        return MODEL_MAP[key]
    if _LEGACY_IMAGE_MODEL_RE.match(raw):
        raise RuntimeError(
            f"LEGACY_MODEL_REJECTED: 已禁用旧版图像模型 '{raw}'，请直接使用最新模型 'Nano Banana 3' (--model 3)。"
        )
    return raw


def resolve_video_model_label(model_arg: str | None) -> str | None:
    """Normalize CLI video model shorthand into the active UI label, rejecting legacy models."""
    if not model_arg:
        return None
    raw = model_arg.strip()
    key = raw.lower()
    if key in ("current", "keep", "auto"):
        return None
    if key in VIDEO_MODEL_MAP:
        return VIDEO_MODEL_MAP[key]
    if _LEGACY_VIDEO_MODEL_RE.match(raw):
        raise RuntimeError(
            f"LEGACY_MODEL_REJECTED: 已禁用旧版视频模型 '{raw}'，请直接使用最新模型 'Omni 1.2 Flash' (--model omni-1.2)。"
        )
    return raw


def resolve_output_path(
    out_arg: str,
    count: int,
    idx: int,
    suggested_name: str,
    default_ext: str = ".jpg",
) -> Path:
    """Resolve the destination file path for the idx-th (1-based) generated image."""
    raw = Path(out_arg).expanduser()
    is_dir_target = out_arg.endswith(("/", "\\")) or raw.is_dir()
    if is_dir_target:
        raw.mkdir(parents=True, exist_ok=True)
        suggested = Path(suggested_name or f"flow_image_{idx}{default_ext}")
        ext = suggested.suffix or default_ext
        if count == 1:
            return raw / f"{suggested.stem}{ext}"
        return raw / f"{suggested.stem}_{idx}{ext}"

    raw.parent.mkdir(parents=True, exist_ok=True)
    suffix = raw.suffix or default_ext
    if count == 1:
        return raw if raw.suffix else raw.with_suffix(suffix)
    return raw.with_name(f"{raw.stem}_{idx}{suffix}")


def validate_transparent_output_arg(out_arg: str, transparent: bool) -> None:
    """Reject non-alpha file extensions (like .jpg) upfront when --transparent is explicitly requested."""
    if not transparent:
        return
    raw = Path(out_arg).expanduser()
    if out_arg.endswith(("/", "\\")) or raw.is_dir():
        return
    ext = raw.suffix.lower()
    if ext and ext not in _ALPHA_OUTPUT_EXTS:
        raise RuntimeError(
            f"TRANSPARENT_REQUIRES_ALPHA_FORMAT: 开启 --transparent 时输出格式 '{ext}' 不支持透明通道，"
            "请改用 .png 或 .webp（或传目录路径自动保存官方 PNG）。"
        )


def prepare_transparent_prompt(prompt: str, transparent: bool) -> str:
    """Ensure transparent-background cue is present when --transparent is enabled."""
    if not transparent:
        return prompt
    low = prompt.lower()
    if any(k in low for k in ("transparent background", "alpha channel", "transparent backdrop")) or "透明背景" in prompt:
        return prompt
    return f"{prompt.rstrip(' .。')}, isolated on a completely transparent background, clean edges, no backdrop"


def inspect_saved_image_alpha(path: Path) -> dict[str, Any]:
    """Inspect a saved image file via Pillow for RGBA alpha channel presence and transparent pixel ratio."""
    try:
        from PIL import Image
    except ImportError:
        return {}
    try:
        with Image.open(path) as img:
            has_alpha = img.mode in ("RGBA", "LA", "PA") or ("transparency" in img.info)
            ratio = 0.0
            if img.mode == "RGBA":
                hist = img.getchannel("A").histogram()
                total = max(1, img.size[0] * img.size[1])
                ratio = round(sum(hist[:16]) / total, 4)
            elif has_alpha:
                rgba = img.convert("RGBA")
                hist = rgba.getchannel("A").histogram()
                total = max(1, rgba.size[0] * rgba.size[1])
                ratio = round(sum(hist[:16]) / total, 4)
            return {
                "format": (img.format or "").upper(),
                "mode": img.mode,
                "hasAlpha": bool(has_alpha),
                "transparentPixelRatio": ratio,
            }
    except Exception:
        return {}


def resolve_video_output_path(
    out_arg: str,
    count: int,
    idx: int,
    suggested_name: str,
    default_ext: str = ".mp4",
) -> Path:
    """Resolve the destination file path for the idx-th (1-based) generated video or GIF."""
    raw = Path(out_arg).expanduser()
    is_dir_target = out_arg.endswith(("/", "\\")) or raw.is_dir()
    if is_dir_target:
        raw.mkdir(parents=True, exist_ok=True)
        suggested = Path(suggested_name or f"flow_video_{idx}{default_ext}")
        ext = suggested.suffix or default_ext
        if count == 1:
            return raw / f"{suggested.stem}{ext}"
        return raw / f"{suggested.stem}_{idx}{ext}"

    raw.parent.mkdir(parents=True, exist_ok=True)
    suffix = raw.suffix or default_ext
    if count == 1:
        return raw if raw.suffix else raw.with_suffix(suffix)
    return raw.with_name(f"{raw.stem}_{idx}{suffix}")


def save_image_to_target(downloaded_file: Path, target_path: Path) -> tuple[int, int]:
    """Save downloaded image to target_path, converting format only when suffix differs."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("缺少 Pillow 依赖，请使用 `uv run --no-project` 执行或安装 `pillow`。") from exc

    with Image.open(downloaded_file) as img:
        width, height = img.size
        src_fmt = (img.format or "").upper()
        dst_ext = target_path.suffix.lower()
        if not dst_ext:
            target_path = target_path.with_suffix(".jpg")
            dst_ext = ".jpg"

        if (
            (dst_ext in (".jpg", ".jpeg") and src_fmt == "JPEG")
            or (dst_ext == ".png" and src_fmt == "PNG")
            or (dst_ext == ".webp" and src_fmt == "WEBP")
        ):
            shutil.copyfile(downloaded_file, target_path)
            return width, height

        converted = img.convert("RGB") if dst_ext in (".jpg", ".jpeg") else img
        converted.save(target_path)
        return width, height


def ensure_utf8_stdout() -> None:
    """Force UTF-8 stdout/stderr on Windows consoles to avoid GBK encoding crashes."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def run_browse_execute(
    browse_exe: Path,
    script_code: str,
    timeout_ms: int = 120000,
    session_name: str | None = None,
) -> dict[str, Any]:
    """Execute a Playwright script via browse CLI (warm named session or one-shot --rm)."""
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(script_code)
        script_path = Path(tf.name)
    try:
        cmd = [str(browse_exe), "execute"]
        if session_name:
            cmd.extend(["--session", session_name])
        else:
            cmd.append("--rm")
        cmd.extend(["--timeout-ms", str(timeout_ms), "--file", str(script_path), "--json"])

        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(30, timeout_ms // 1000 + 30),
        )
    finally:
        script_path.unlink(missing_ok=True)

    raw = (res.stdout or "").strip()
    if not raw:
        raise RuntimeError(f"browse execute 未返回 JSON（rc={res.returncode}）: {(res.stderr or '').strip()}")
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"browse execute JSON 解析失败: {raw[:400]}") from exc

    if not envelope.get("ok") or envelope.get("isError"):
        err = envelope.get("error") or envelope.get("text") or res.stderr
        raise RuntimeError(f"browse execute 失败: {err}")
    return envelope


def build_browse_status_script(flow_url: str = FLOW_URL) -> str:
    """Build a short browse execute script that checks Flow authentication."""
    return f"""
await page.goto({json.dumps(flow_url)}, {{ waitUntil: "domcontentloaded", timeout: 45000 }});
await page.locator('button[aria-label="Settings trigger"], button:has-text("New project"), a[href*="accounts"], button:has-text("Create with Flow"), button:has-text("使用 Google Flow 创建"), input[type="email"]').first().waitFor({{ state: "visible", timeout: 15000 }}).catch(() => {{}});
await page.waitForTimeout(300);
const bodyText = await page.locator("body").innerText().catch(() => "");
return {{ url: page.url(), title: await page.title().catch(() => ""), bodyText: bodyText.slice(0, 2600) }};
""".strip()


def build_browse_inspect_script(target_url: str, screenshot_name: str | None) -> str:
    """Build a browse execute script that collects visible controls and optional screenshot."""
    return f"""
const TARGET_URL = {json.dumps(target_url)};
const SHOT_NAME = {json.dumps(screenshot_name)};
await page.goto(TARGET_URL, {{ waitUntil: "domcontentloaded", timeout: 45000 }});
await page.locator('button, a').first().waitFor({{ state: "visible", timeout: 15000 }});
await page.waitForTimeout(800);
const inv = await page.evaluate(() => {{
  const isVisible = (el) => {{
    const s = window.getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden" || s.opacity === "0") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }};
  const sel = 'button, a, textarea, input, select, [role="button"], [role="tab"], [role="combobox"], [role="menuitem"], [role="option"], [contenteditable="true"]';
  const controls = [];
  for (const el of document.querySelectorAll(sel)) {{
    if (!isVisible(el)) continue;
    const r = el.getBoundingClientRect();
    controls.push({{
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute("role") || "",
      type: el.getAttribute("type") || "",
      ariaLabel: el.getAttribute("aria-label") || "",
      placeholder: el.getAttribute("placeholder") || "",
      dataTestId: el.getAttribute("data-testid") || "",
      text: (el.innerText || el.textContent || "").trim().replace(/\\s+/g, " ").slice(0, 120),
      disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true"),
      bbox: {{ x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) }},
    }});
  }}
  return {{
    url: window.location.href,
    title: document.title,
    controlCount: controls.length,
    controls: controls.slice(0, 160),
    bodyTextSample: (document.body?.innerText || "").trim().slice(0, 2000),
  }};
}});
let shotPath = null;
if (SHOT_NAME) {{
  shotPath = files.path(SHOT_NAME);
  await page.screenshot({{ path: shotPath, fullPage: false }});
}}
return {{ inventory: inv, shotPath }};
""".strip()


def build_browse_generate_script(params: dict[str, Any]) -> str:
    """Build a warm-session-aware Playwright script executed inside browse relay for Flow."""
    params_json = json.dumps(params, ensure_ascii=False)
    return f"""
const PARAMS = {params_json};

async function listTileSrcs() {{
  return await page.evaluate(() =>
    Array.from(document.querySelectorAll('img[alt*="Tile displaying"], img[src*="flow.google.com/asb/"]'))
      .filter((img) => Math.max(img.naturalWidth, img.naturalHeight) >= 256 && (img.currentSrc || img.src || "").includes("/asb/"))
      .map((img) => img.currentSrc || img.src)
  );
}}

const desiredUrl = PARAMS.projectUrl || "";
let currentUrl = page.url() || "";
let warmHit = false;

if (desiredUrl && currentUrl.startsWith(desiredUrl) && !currentUrl.includes("/edit/")) {{
  warmHit = true;
}} else if (desiredUrl && currentUrl.startsWith(desiredUrl) && currentUrl.includes("/edit/")) {{
  const doneBtn = page.locator('button[aria-label="Done editing"], button[aria-label="Back button to go to previous page"]').first();
  if (await doneBtn.isVisible().catch(() => false)) {{
    await doneBtn.click({{ timeout: 10000 }});
    await page.waitForURL((u) => !u.pathname.includes("/edit/"), {{ timeout: 10000 }}).catch(() => {{}});
    warmHit = (page.url() || "").startsWith(desiredUrl) && !(page.url() || "").includes("/edit/");
  }}
}}

if (!warmHit) {{
  const startUrl = desiredUrl || PARAMS.flowUrl;
  await page.goto(startUrl, {{ waitUntil: "domcontentloaded", timeout: 45000 }});
  await page.locator('button[aria-label="Flow Agent"], button:has-text("New project"), a[href*="accounts"], button:has-text("Create with Flow"), button:has-text("使用 Google Flow 创建")').first().waitFor({{ state: "visible", timeout: 15000 }}).catch(() => {{}});
}}

currentUrl = (page.url() || "").toLowerCase();
const bodySample = await page.locator("body").innerText().catch(() => "");
if (currentUrl.includes("accounts.google.com") || currentUrl.includes("/about") || (bodySample.includes("Create with Flow") && bodySample.length < 2500)) {{
  return {{ ok: false, errorCode: "AUTH_REQUIRED", url: page.url() }};
}}

if (!currentUrl.includes("/project/")) {{
  const newProj = page.getByRole("button", {{ name: "New project" }}).or(page.locator("button:has-text('New project')")).first();
  await newProj.click({{ timeout: 15000 }});
  await page.waitForURL("**/project/**", {{ timeout: 20000 }});
  await page.locator('button[aria-label="Flow Agent"]').first().waitFor({{ state: "visible", timeout: 15000 }});
}}

const projectUrl = page.url();

const closeBtn = page.locator('button[aria-label="Close"]');
if ((await closeBtn.count()) > 0 && (await closeBtn.first().isVisible().catch(() => false))) {{
  await closeBtn.first().click({{ timeout: 10000 }});
}}

const toggle = page.locator('button[aria-label="Flow Agent"]').first();
await toggle.waitFor({{ state: "visible", timeout: 15000 }});
if ((await toggle.innerText()).trim() === "spark") {{
  await toggle.click({{ timeout: 10000 }});
}}

const settingsBtn = page.locator('button[aria-label="Settings trigger"]').first();
await settingsBtn.waitFor({{ state: "visible", timeout: 10000 }});
await settingsBtn.click({{ timeout: 10000 }});
const imgRadio = page.locator('button[role="radio"]:has-text("Image")').first();
await imgRadio.waitFor({{ state: "visible", timeout: 10000 }});
await imgRadio.click({{ timeout: 10000 }});

if (PARAMS.modelLabel) {{
  const modelBtn = page.locator('button[aria-label="Select model family"]').first();
  const currentModel = (await modelBtn.innerText()).trim();
  if (!currentModel.toLowerCase().includes(PARAMS.modelLabel.toLowerCase())) {{
    await modelBtn.click({{ timeout: 10000 }});
    const opt = page.locator(`.cdk-overlay-container [role="menuitem"]:has-text("${{PARAMS.modelLabel}}"), .cdk-overlay-container [role="option"]:has-text("${{PARAMS.modelLabel}}")`).first();
    await opt.waitFor({{ state: "visible", timeout: 10000 }});
    await opt.click({{ timeout: 10000 }});
    await page.waitForTimeout(150);
  }}
}}

const genResTarget = PARAMS.quality === "1k" ? "1k" : "2k";
const resRadio = page.locator(`.cdk-overlay-container button[role="radio"]`).filter({{ hasText: new RegExp(`^${{genResTarget}}$`, "i") }}).first();
if ((await resRadio.count()) > 0 && (await resRadio.isVisible().catch(() => false))) {{
  await resRadio.click({{ timeout: 10000 }});
}}

const aspectDd = page.locator('.cdk-overlay-container button[aria-label^="Aspect ratio:"]').first();
if ((await aspectDd.count()) > 0 && (await aspectDd.isVisible().catch(() => false))) {{
  const curAspect = (await aspectDd.innerText()).trim();
  if (!curAspect.includes(PARAMS.aspect)) {{
    await aspectDd.click({{ timeout: 10000 }});
    const aOpt = page.locator(`.cdk-overlay-container [role="menuitemradio"], .cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="option"]`).filter({{ hasText: new RegExp(`^${{PARAMS.aspect.replace(/[:]/g, "\\\\$&")}}(\\\\s|$)`) }}).first();
    await aOpt.waitFor({{ state: "visible", timeout: 10000 }});
    await aOpt.click({{ timeout: 10000 }});
  }}
}} else {{
  await page.locator(`button[role="radio"]:has-text("${{PARAMS.aspect}}")`).first().click({{ timeout: 10000 }});
}}

await page.locator(`button[role="radio"]:has-text("x${{PARAMS.count}}")`).first().click({{ timeout: 10000 }});

if (PARAMS.thinkingLabel) {{
  const thRadio = page.locator(`.cdk-overlay-container button[role="radio"]`).filter({{ hasText: new RegExp(`^${{PARAMS.thinkingLabel}}$`, "i") }}).first();
  if ((await thRadio.count()) > 0) {{
    await thRadio.click({{ timeout: 10000 }});
  }}
}}

await page.keyboard.press("Escape");
await imgRadio.waitFor({{ state: "hidden", timeout: 5000 }}).catch(() => {{}});

const beforeSet = new Set(await listTileSrcs());

const textbox = page.locator('div[role="textbox"][aria-label="What do you want to create?"]').first();
await textbox.click({{ timeout: 10000 }});
await textbox.fill(PARAMS.prompt);

const submitBtn = page.locator('button[aria-label="Start generation"]').first();
await submitBtn.waitFor({{ state: "visible", timeout: 10000 }});
for (let i = 0; i < 10; i++) {{
  if (!(await submitBtn.isDisabled())) break;
  await page.waitForTimeout(100);
}}
if (await submitBtn.isDisabled()) {{
  return {{ ok: false, errorCode: "SUBMIT_DISABLED", url: projectUrl }};
}}
await submitBtn.click({{ timeout: 10000 }});

const deadline = Date.now() + PARAMS.timeoutMs;
let newSrcs = [];
while (Date.now() < deadline) {{
  await page.waitForTimeout(450);
  const current = await listTileSrcs();
  const diff = current.filter((s) => !beforeSet.has(s));
  if (diff.length >= PARAMS.count) {{
    newSrcs = diff.slice(0, PARAMS.count);
    break;
  }}
}}

if (newSrcs.length < PARAMS.count) {{
  return {{ ok: false, errorCode: "TIMEOUT", found: newSrcs.length, url: projectUrl }};
}}

const outputs = [];
const dlLoops = PARAMS.quality === "2k" ? 360 : 120;

for (let idx = 0; idx < newSrcs.length; idx++) {{
  const src = newSrcs[idx];
  const tile = page.locator(`img[src="${{src}}"]`).first();
  await tile.scrollIntoViewIfNeeded({{ timeout: 5000 }});
  await tile.click({{ timeout: 15000 }});
  await page.waitForURL("**/edit/**", {{ timeout: 15000 }});

  const dlTrigger = page.locator('button[aria-label="Download media"]').first();
  await dlTrigger.waitFor({{ state: "visible", timeout: 15000 }});

  await page.evaluate(() => {{
    window.__flowCapture = {{ anchors: [], blobs: [] }};
    window.__flowBlobMap = window.__flowBlobMap || new Map();
    if (!window.__flowHookInstalled) {{
      window.__flowHookInstalled = true;
      const origCreate = URL.createObjectURL.bind(URL);
      URL.createObjectURL = function(obj) {{
        const u = origCreate(obj);
        if (obj instanceof Blob) {{
          window.__flowBlobMap.set(u, obj);
          if (window.__flowCapture) {{
            window.__flowCapture.blobs.push({{ url: u, size: obj.size, type: obj.type }});
          }}
        }}
        return u;
      }};
      const origClick = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function() {{
        if (window.__flowCapture && (this.download || (this.href && this.href.startsWith("blob:")))) {{
          window.__flowCapture.anchors.push({{ href: this.href, download: this.download }});
          return;
        }}
        return origClick.apply(this, arguments);
      }};
    }}
  }}, undefined, undefined, false);

  await dlTrigger.click({{ timeout: 15000 }});
  const qualityItem = page.locator(`button[role="menuitem"]:has-text("${{PARAMS.qualityLabel}}")`).first();
  await qualityItem.waitFor({{ state: "visible", timeout: 10000 }});
  await qualityItem.click({{ timeout: 15000 }});

  let captured = null;
  for (let i = 0; i < dlLoops; i++) {{
    await page.waitForTimeout(150);
    const res = await page.evaluate(() => window.__flowCapture, undefined, undefined, false);
    if (res && res.anchors && res.anchors.length > 0) {{
      captured = res.anchors[res.anchors.length - 1];
      break;
    }}
  }}
  if (!captured || !captured.href) {{
    return {{ ok: false, errorCode: "DOWNLOAD_CAPTURE_FAILED", index: idx + 1, url: page.url() }};
  }}

  const b64 = await page.evaluate(async (u) => {{
    const blob = window.__flowBlobMap && window.__flowBlobMap.get(u);
    const buf = blob ? await blob.arrayBuffer() : await (await fetch(u)).arrayBuffer();
    if (window.__flowBlobMap) window.__flowBlobMap.delete(u);
    const bytes = new Uint8Array(buf);
    let binary = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {{
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }}
    return btoa(binary);
  }}, captured.href, undefined, false);

  const bin = Buffer.from(b64, "base64");
  const tempPath = await files.write(`flow_gen_${{Date.now()}}_${{idx + 1}}.jpg`, bin);
  outputs.push({{
    tempPath,
    suggestedFilename: captured.download || `flow_${{idx + 1}}.jpg`,
    bytes: bin.length,
  }});

  const doneBtn = page.locator('button[aria-label="Done editing"], button[aria-label="Back button to go to previous page"]').first();
  if (await doneBtn.isVisible().catch(() => false)) {{
    await doneBtn.click({{ timeout: 10000 }});
    await page.waitForURL((u) => !u.pathname.includes("/edit/"), {{ timeout: 10000 }}).catch(() => {{}});
  }} else if (idx + 1 < newSrcs.length) {{
    await page.goto(projectUrl, {{ waitUntil: "domcontentloaded", timeout: 30000 }});
  }}
}}

return {{ ok: true, warmHit, projectUrl, outputs }};
""".strip()


@contextmanager
def open_flow_context(
    cfg: FlowConfig,
    headless: bool = True,
    source: str = "auto",
) -> Iterator[tuple[Any, Any, str]]:
    """Attach to daily Chrome (DevToolsActivePort) or open dedicated Flow Chrome profile."""
    from playwright.sync_api import sync_playwright

    daily_port = read_daily_devtools_port() if source in ("auto", "daily") else None

    if source == "daily" and daily_port is None:
        raise RuntimeError(
            "未检测到日常 Chrome 开启远程调试。请在你正在用的 Chrome 地址栏打开 "
            "chrome://inspect/#remote-debugging 并勾选 'Allow remote debugging for this browser instance'。"
        )

    with sync_playwright() as p:
        if daily_port is not None:
            browser = p.chromium.connect_over_cdp("chrome", timeout=65000)
            if not browser.contexts:
                raise RuntimeError("已连接日常 Chrome，但未找到可用浏览器上下文。")
            context = browser.contexts[0]
            page = context.new_page()
            try:
                yield context, page, "daily-chrome"
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                browser.close()
            return

        cfg.home_dir.mkdir(parents=True, exist_ok=True)
        cfg.profile_dir.mkdir(parents=True, exist_ok=True)

        if is_cdp_available(cfg.cdp_port):
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{cfg.cdp_port}", timeout=30000)
            if not browser.contexts:
                raise RuntimeError(f"CDP 端口 {cfg.cdp_port} 上未找到可用浏览器上下文。")
            context = browser.contexts[0]
            page = context.new_page()
            try:
                yield context, page, "dedicated-cdp"
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                browser.close()
            return

        try:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(cfg.profile_dir),
                executable_path=str(cfg.chrome_exe),
                headless=headless,
                accept_downloads=True,
                viewport={"width": 1440, "height": 900},
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            msg = str(exc)
            if "ProcessSingleton" in msg or "lock" in msg.lower() or "in use" in msg.lower():
                raise RuntimeError(
                    f"专用 Profile {cfg.profile_dir} 正在被未开启调试端口的 Chrome 占用。"
                    "请关闭该窗口，或改用 login 命令启动。"
                ) from exc
            raise

        page = context.pages[0] if context.pages else context.new_page()
        try:
            yield context, page, "dedicated-persistent"
        finally:
            context.close()


def goto_url(page: Any, target_url: str, wait_ms: int = 2500) -> dict[str, Any]:
    """Navigate to target_url and return the classified page state."""
    page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(wait_ms)
    body_text = ""
    try:
        body_text = page.locator("body").inner_text(timeout=5000)
    except Exception:
        pass
    state = classify_page_state(page.url, body_text)
    try:
        state["title"] = page.title()
    except Exception:
        state["title"] = ""
    return state


def collect_dom_inventory(page: Any) -> dict[str, Any]:
    """Capture interactive UI controls and text summary from the active Flow page."""
    return page.evaluate(
        """() => {
            const isVisible = (el) => {
                const style = window.getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const selector = 'button, a, textarea, input, select, [role="button"], [role="tab"], [role="combobox"], [role="menuitem"], [role="option"], [contenteditable="true"]';
            const controls = [];
            for (const el of document.querySelectorAll(selector)) {
                if (!isVisible(el)) continue;
                const r = el.getBoundingClientRect();
                controls.push({
                    tag: el.tagName.toLowerCase(),
                    role: el.getAttribute('role') || '',
                    type: el.getAttribute('type') || '',
                    ariaLabel: el.getAttribute('aria-label') || '',
                    placeholder: el.getAttribute('placeholder') || '',
                    dataTestId: el.getAttribute('data-testid') || '',
                    text: (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
                    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                    bbox: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
                });
            }
            return {
                url: window.location.href,
                title: document.title,
                controlCount: controls.length,
                controls: controls.slice(0, 160),
                bodyTextSample: (document.body?.innerText || '').trim().slice(0, 2000),
            };
        }"""
    )


def list_tile_image_srcs(page: Any) -> list[str]:
    """Return all rendered Flow media tile image src URLs with max(width, height) >= 256."""
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('img[alt*="Tile displaying"], img[src*="flow.google.com/asb/"]'))
            .filter(img => Math.max(img.naturalWidth, img.naturalHeight) >= 256 && (img.currentSrc || img.src || '').includes('/asb/'))
            .map(img => img.currentSrc || img.src)"""
    )


def open_project_editor(page: Any, project_url: str | None, flow_url: str = FLOW_URL) -> str:
    """Open an existing project URL or create a fresh project from the Flow workspace."""
    if project_url:
        state = goto_url(page, project_url, wait_ms=2500)
        if not state["authenticated"]:
            raise RuntimeError(f"AUTH_REQUIRED: 目标项目页需要登录（状态={state['state']}）。")
        return page.url

    state = goto_url(page, flow_url, wait_ms=2500)
    if not state["authenticated"]:
        raise RuntimeError(f"AUTH_REQUIRED: 当前未登录 Google Flow（状态={state['state']}）。")

    if "/project/" in (page.url or ""):
        return page.url

    new_proj = page.get_by_role("button", name="New project").or_(page.locator("button:has-text('New project')")).first
    new_proj.click(timeout=10000)
    page.wait_for_url("**/project/**", timeout=20000)
    page.wait_for_timeout(2000)
    return page.url


def configure_direct_image_bar(
    page: Any,
    aspect: str,
    count: int,
    model_label: str | None,
    thinking_label: str | None,
    quality: str = "2k",
) -> None:
    """Switch Flow project into Direct Generation mode and apply image settings."""
    close_btn = page.locator('button[aria-label="Close"]')
    if close_btn.count() > 0 and close_btn.first.is_visible():
        close_btn.first.click(timeout=5000)
        page.wait_for_timeout(400)

    toggle = page.locator('button[aria-label="Flow Agent"]').first
    toggle.wait_for(state="visible", timeout=10000)
    if (toggle.inner_text() or "").strip() == "spark":
        toggle.click(timeout=5000)
        page.wait_for_timeout(500)

    settings_btn = page.locator('button[aria-label="Settings trigger"]').first
    settings_btn.click(timeout=5000)
    page.wait_for_timeout(300)

    page.locator('button[role="radio"]:has-text("Image")').first.click(timeout=5000)
    page.wait_for_timeout(150)

    if model_label:
        model_btn = page.locator('button[aria-label="Select model family"]').first
        current_model = (model_btn.inner_text() or "").strip()
        if model_label.lower() not in current_model.lower():
            model_btn.click(timeout=5000)
            page.wait_for_timeout(250)
            option = page.locator(
                f'.cdk-overlay-container [role="menuitem"]:has-text("{model_label}"), '
                f'.cdk-overlay-container [role="option"]:has-text("{model_label}")'
            ).first
            option.click(timeout=5000)
            page.wait_for_timeout(200)

    gen_res = "1k" if quality.lower() == "1k" else "2k"
    res_radio = page.locator('.cdk-overlay-container button[role="radio"]').filter(has_text=re.compile(rf"^{gen_res}$", re.I)).first
    if res_radio.count() > 0 and res_radio.is_visible():
        res_radio.click(timeout=5000)

    aspect_dd = page.locator('.cdk-overlay-container button[aria-label^="Aspect ratio:"]').first
    if aspect_dd.count() > 0 and aspect_dd.is_visible():
        if aspect not in (aspect_dd.inner_text() or ""):
            aspect_dd.click(timeout=5000)
            page.wait_for_timeout(200)
            opt = page.locator(
                '.cdk-overlay-container [role="menuitemradio"], '
                '.cdk-overlay-container [role="menuitem"], '
                '.cdk-overlay-container [role="option"]'
            ).filter(has_text=re.compile(rf"^{re.escape(aspect)}(\s|$)")).first
            opt.click(timeout=5000)
            page.wait_for_timeout(150)
    else:
        page.locator(f'button[role="radio"]:has-text("{aspect}")').first.click(timeout=5000)

    page.locator(f'button[role="radio"]:has-text("x{count}")').first.click(timeout=5000)

    if thinking_label:
        th_radio = page.locator('.cdk-overlay-container button[role="radio"]').filter(
            has_text=re.compile(rf"^{re.escape(thinking_label)}$", re.I)
        ).first
        if th_radio.count() > 0 and th_radio.is_visible():
            th_radio.click(timeout=5000)

    page.keyboard.press("Escape")
    page.wait_for_timeout(250)


def submit_prompt_and_wait(page: Any, prompt: str, count: int, timeout_s: int) -> list[str]:
    """Fill prompt, trigger generation, and wait until `count` new image tiles appear."""
    before_srcs = set(list_tile_image_srcs(page))

    textbox = page.locator('div[role="textbox"][aria-label="What do you want to create?"]').first
    textbox.click(timeout=5000)
    textbox.fill(prompt)
    page.wait_for_timeout(300)

    submit_btn = page.locator('button[aria-label="Start generation"]').first
    submit_btn.wait_for(state="visible", timeout=5000)
    if submit_btn.is_disabled():
        raise RuntimeError("提交按钮仍处于禁用状态，请检查提示词输入或账号额度。")
    submit_btn.click(timeout=5000)

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        page.wait_for_timeout(500)
        current_srcs = list_tile_image_srcs(page)
        new_srcs = [src for src in current_srcs if src not in before_srcs]
        if len(new_srcs) >= count:
            return new_srcs[:count]

    raise TimeoutError(f"等待生成 {count} 张图片超时（>{timeout_s}s）。")


def download_tile_images(
    page: Any,
    project_url: str,
    new_srcs: list[str],
    out_arg: str,
    quality: str,
) -> list[dict[str, Any]]:
    """Open each generated tile, download the chosen quality, and save to disk."""
    menu_label = QUALITY_MENU_MAP[quality]
    dl_timeout_ms = 90000 if quality == "2k" else 30000
    saved_items: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="flow_dl_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, src in enumerate(new_srcs, start=1):
            tile = page.locator(f'img[src="{src}"]').first
            tile.scroll_into_view_if_needed(timeout=5000)
            tile.click(timeout=10000)
            page.wait_for_url("**/edit/**", timeout=15000)

            dl_trigger = page.locator('button[aria-label="Download media"]').first
            dl_trigger.wait_for(state="visible", timeout=15000)
            dl_trigger.click(timeout=5000)
            page.wait_for_timeout(400)

            menu_item = page.locator(f'button[role="menuitem"]:has-text("{menu_label}")').first
            menu_item.wait_for(state="visible", timeout=5000)
            with page.expect_download(timeout=dl_timeout_ms) as dl_info:
                menu_item.click(timeout=5000)
            download = dl_info.value

            raw_tmp = tmp_root / f"raw_{idx}_{download.suggested_filename or 'image.jpg'}"
            download.save_as(str(raw_tmp))

            target_path = resolve_output_path(out_arg, len(new_srcs), idx, download.suggested_filename or "flow.jpg")
            width, height = save_image_to_target(raw_tmp, target_path)
            saved_items.append(
                {
                    "path": str(target_path.resolve()),
                    "width": width,
                    "height": height,
                    "bytes": target_path.stat().st_size,
                    "suggestedFilename": download.suggested_filename,
                }
            )

            if idx < len(new_srcs):
                done_btn = page.locator('button[aria-label="Done editing"], button[aria-label="Back button to go to previous page"]').first
                if done_btn.is_visible():
                    done_btn.click(timeout=5000)
                    page.wait_for_timeout(1000)
                else:
                    page.goto(project_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1200)

    return saved_items


def _should_use_pond(source: str) -> tuple[bool, pond_backend.PondHttpClient | None, dict[str, Any] | None]:
    if source not in ("auto", "pond"):
        return False, None, None
    client = pond_backend.PondHttpClient()
    status = client.ensure_ready(auto_wake=True, wait_browser_secs=6.0 if source == "pond" else 1.5)
    if pond_backend.is_pond_connected(status):
        return True, client, status
    if source == "pond":
        raise RuntimeError(
            "Pond 浏览器扩展未在线。请确认日常 Chrome 已打开且 Pond 扩展已配对，或运行 "
            "`pond status` 检查本地中继（127.0.0.1:19816）。"
        )
    return False, client, status


def _should_use_browse(source: str) -> tuple[bool, Path | None, dict[str, Any] | None]:
    if source not in ("auto", "browse"):
        return False, None, None
    browse_exe = find_browse_executable()
    status = get_browse_status(browse_exe, auto_wake=True)
    if is_browse_connected(status):
        return True, browse_exe, status
    if source == "browse":
        hint = "运行 `schtasks /Run /TN OpenCodeBrowseRelay` " if os.name == "nt" else "启动本地 OpenCode Browse 中继"
        raise RuntimeError(
            f"OpenCode Browse 扩展未在线。请确认日常 Chrome 已打开且安装了 OpenCode Browse 扩展，或{hint}后重试。"
        )
    return False, browse_exe, status


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    flow_home_url = build_flow_home_url(authuser)
    use_pond, pond_client, pond_status = _should_use_pond(args.source)
    use_browse, browse_exe, browse_status = (False, None, None) if use_pond else _should_use_browse(args.source)
    daily_port = read_daily_devtools_port()
    saved_project = load_saved_project_url(cfg.state_file, authuser=authuser)

    try:
        if use_pond and pond_client is not None:
            explicit_url = flow_home_url if authuser is not None else None
            state = pond_backend.check_status_via_pond(pond_client, classify_page_state, flow_url=explicit_url)
            browsers = (pond_status or {}).get("browsers") or []
            state["pondBrowser"] = browsers[0].get("browser_id") if browsers else "connected"
            state["dailyChromeDebugging"] = daily_port is not None
            state["defaultProjectUrl"] = saved_project
            if authuser is not None:
                state["authuser"] = authuser
        elif use_browse and browse_exe is not None:
            env = run_browse_execute(browse_exe, build_browse_status_script(flow_home_url), timeout_ms=45000)
            val = env.get("value") or {}
            state = classify_page_state(val.get("url", ""), val.get("bodyText", ""))
            state["title"] = val.get("title", "")
            state["mode"] = "browse-extension"
            browsers = ((browse_status or {}).get("extension") or {}).get("browsers") or []
            state["browseBrowser"] = browsers[0].get("id") if browsers else "connected"
            state["dailyChromeDebugging"] = daily_port is not None
            state["defaultProjectUrl"] = saved_project
        else:
            cfg = load_config(args.profile_dir, args.port, require_chrome=True)
            dedicated_cdp_up = is_cdp_available(cfg.cdp_port)
            with open_flow_context(cfg, headless=not args.headed, source=args.source) as (_, page, mode):
                state = goto_url(page, flow_home_url)
                state["mode"] = mode
                state["browseConnected"] = False
                state["dailyChromeDebugging"] = daily_port is not None
                state["dedicatedCdpRunning"] = dedicated_cdp_up
                state["profileDir"] = str(cfg.profile_dir)
                state["defaultProjectUrl"] = saved_project
    finally:
        if pond_client is not None:
            pond_client.close()

    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        auth_label = "已登录 (workspace)" if state["authenticated"] else f"未登录 ({state['state']})"
        print(f"状态: {auth_label}")
        print(f"连接模式: {state['mode']} | URL: {state['url']}")
        if state.get("account"):
            print(f"当前账号: {state['account']}")
        if state.get("credits") is not None:
            print(f"可用积分: {state['credits']} credits")
        if saved_project:
            print(f"复用项目: {saved_project}")

    return 0 if state["authenticated"] else 2


def cmd_credits(args: argparse.Namespace) -> int:
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    flow_home_url = build_flow_home_url(authuser)
    use_pond, pond_client, _ = _should_use_pond("pond" if args.source in ("auto", "pond") else args.source)
    if not use_pond or pond_client is None:
        if pond_client is not None:
            pond_client.close()
        raise RuntimeError("credits 仅支持 Pond 后端（请确认 PondRelay 已连接 Chrome）。")
    try:
        try:
            info = pond_backend.fetch_credits_via_pond(
                pond_client,
                flow_url=flow_home_url,
                navigate_if_needed=True,
            )
        except RuntimeError as exc:
            if "AUTH_REQUIRED" in str(exc):
                print(str(exc), file=sys.stderr)
                return 2
            raise
    finally:
        pond_client.close()
    if authuser is not None:
        info["authuser"] = authuser
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        acct = f" | 账号: {info['account']}" if info.get("account") else ""
        print(f"可用积分: {info['credits']} credits{acct}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    explicit_url = validate_flow_url(args.url, flag_name="--url") if args.url else None
    target_url = explicit_url or build_flow_home_url(authuser)
    use_pond, pond_client, _ = _should_use_pond(args.source)
    use_browse, browse_exe, _ = (False, None, None) if use_pond else _should_use_browse(args.source)

    try:
        if use_pond and pond_client is not None:
            inventory, state = pond_backend.inspect_via_pond(
                pond_client, target_url, args.screenshot, classify_page_state
            )
            mode = "pond-extension"
        elif use_browse and browse_exe is not None:
            shot_name = f"flow_inspect_{int(time.time())}.png" if args.screenshot else None
            env = run_browse_execute(browse_exe, build_browse_inspect_script(target_url, shot_name), timeout_ms=60000)
            val = env.get("value") or {}
            inventory = val.get("inventory") or {}
            state = classify_page_state(inventory.get("url", ""), inventory.get("bodyTextSample", ""))
            state["title"] = inventory.get("title", "")
            mode = "browse-extension"
            inventory["mode"] = mode
            inventory["authState"] = state
            if args.screenshot and val.get("shotPath"):
                shot_dst = Path(args.screenshot).expanduser()
                shot_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(val["shotPath"], shot_dst)
                Path(val["shotPath"]).unlink(missing_ok=True)
                inventory["screenshot"] = str(shot_dst)
        else:
            cfg = load_config(args.profile_dir, args.port, require_chrome=True)
            with open_flow_context(cfg, headless=not args.headed, source=args.source) as (_, page, mode):
                state = goto_url(page, target_url, wait_ms=3000)
                inventory = collect_dom_inventory(page)
                inventory["mode"] = mode
                inventory["authState"] = state
                if args.screenshot:
                    shot_path = Path(args.screenshot).expanduser()
                    shot_path.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(shot_path), full_page=False)
                    inventory["screenshot"] = str(shot_path)
    finally:
        if pond_client is not None:
            pond_client.close()

    payload = json.dumps(inventory, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
        print(f"已写入DOM探针结果: {out_path} (模式 {mode}，可见控件 {inventory.get('controlCount', 0)} 个)")
    else:
        print(payload)
    return 0 if state["authenticated"] else 2


def cmd_login(args: argparse.Namespace) -> int:
    from playwright.sync_api import sync_playwright

    cfg = load_config(args.profile_dir, args.port, require_chrome=True)
    cfg.home_dir.mkdir(parents=True, exist_ok=True)
    cfg.profile_dir.mkdir(parents=True, exist_ok=True)

    if is_cdp_available(cfg.cdp_port):
        print(f"检测到端口 {cfg.cdp_port} 上已有 Google Flow 专用 Chrome 在运行，正在复用检查登录态...")
        with open_flow_context(cfg, headless=False, source="dedicated") as (_, page, _):
            state = goto_url(page, FLOW_URL, wait_ms=2000)
        if state["authenticated"]:
            print(f"LOGIN_OK: 当前已处于登录状态 ({state['url']})")
            return 0
        print("当前窗口尚未完成 Google 登录，请在已打开的 Chrome 窗口内登录 Google Flow。")
        return 2

    cmd = [
        str(cfg.chrome_exe),
        f"--user-data-dir={cfg.profile_dir}",
        f"--remote-debugging-port={cfg.cdp_port}",
        "--no-first-run",
        "--no-default-browser-check",
        FLOW_URL,
    ]
    print(f"正在启动独立 Chrome（Profile: {cfg.profile_dir}，CDP端口: {cfg.cdp_port}）...")
    print("请在弹出的 Chrome 窗口中完成 Google 账号登录，直到进入 Flow 创作主界面。")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    cdp_ready = False
    for _ in range(40):
        if is_cdp_available(cfg.cdp_port):
            cdp_ready = True
            break
        if proc.poll() is not None:
            print(
                "Chrome 启动后立即退出——通常是因为该 Profile 目录正被另一个未开启调试端口的 Chrome 占用。",
                file=sys.stderr,
            )
            return 1
        time.sleep(0.3)

    if not cdp_ready:
        print(f"警告: 未能连接到 CDP 端口 {cfg.cdp_port}，请手动完成登录后关闭浏览器窗口。")
        proc.wait()
        return 0

    notified = False
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{cfg.cdp_port}")
            try:
                while proc.poll() is None:
                    try:
                        for ctx in browser.contexts:
                            for pg in ctx.pages:
                                if "flow.google.com" in (pg.url or "").lower():
                                    body = ""
                                    try:
                                        body = pg.locator("body").inner_text(timeout=1000)
                                    except Exception:
                                        pass
                                    st = classify_page_state(pg.url, body)
                                    if st["authenticated"] and not notified:
                                        notified = True
                                        print(f"LOGIN_OK: 已检测到 Google Flow 登录成功 ({pg.url})")
                                        print("你可以保持该 Chrome 窗口开启（后续命令可秒连），或直接关闭窗口。")
                                        if args.exit_on_login:
                                            return 0
                    except Exception:
                        pass
                    time.sleep(1.5)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except KeyboardInterrupt:
        print("\n已停止监控（Chrome 窗口保持打开，登录态已保留在 Profile 目录）。")
    return 0


def _generate_via_browse(
    cfg: FlowConfig,
    browse_exe: Path,
    browse_status: dict[str, Any] | None,
    args: argparse.Namespace,
    project_url: str | None,
    model_label: str | None,
    thinking_label: str | None,
    flow_home_url: str = FLOW_URL,
    authuser: int | None = None,
) -> tuple[str, list[dict[str, Any]], str, bool]:
    ensure_browse_session(browse_exe, browse_status, BROWSE_SESSION_NAME)
    params = {
        "flowUrl": flow_home_url,
        "projectUrl": project_url,
        "prompt": args.prompt,
        "aspect": args.aspect,
        "aspectIcon": ASPECT_ICON_MAP.get(args.aspect, ""),
        "count": args.count,
        "modelLabel": model_label,
        "thinkingLabel": thinking_label,
        "quality": args.quality,
        "qualityLabel": QUALITY_MENU_MAP[args.quality],
        "timeoutMs": args.timeout * 1000,
    }
    script = build_browse_generate_script(params)
    total_timeout_ms = (args.timeout + (120 if args.quality in ("2k", "4k") else 60)) * 1000

    try:
        env = run_browse_execute(browse_exe, script, timeout_ms=total_timeout_ms, session_name=BROWSE_SESSION_NAME)
    except RuntimeError:
        reset_browse_session(browse_exe, BROWSE_SESSION_NAME)
        env = run_browse_execute(browse_exe, script, timeout_ms=total_timeout_ms, session_name=BROWSE_SESSION_NAME)

    val = env.get("value") or {}
    if not val.get("ok"):
        code = val.get("errorCode", "UNKNOWN")
        if code == "AUTH_REQUIRED":
            raise RuntimeError(f"AUTH_REQUIRED: 日常 Chrome 中未登录 Google Flow ({val.get('url', '')})。")
        raise RuntimeError(f"Google Flow 生成失败（{code}）: {val}")

    resolved_project_url = val.get("projectUrl", "")
    if resolved_project_url:
        save_project_url(cfg.state_file, resolved_project_url, authuser=authuser)

    raw_outputs = val.get("outputs") or []
    saved_items: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_outputs, start=1):
        tmp_path = Path(item["tempPath"])
        try:
            target_path = resolve_output_path(args.out, len(raw_outputs), idx, item.get("suggestedFilename", "flow.jpg"))
            width, height = save_image_to_target(tmp_path, target_path)
            saved_items.append(
                {
                    "path": str(target_path.resolve()),
                    "width": width,
                    "height": height,
                    "bytes": target_path.stat().st_size,
                    "suggestedFilename": item.get("suggestedFilename"),
                }
            )
        finally:
            tmp_path.unlink(missing_ok=True)
    return resolved_project_url, saved_items, "browse-extension", bool(val.get("warmHit"))


def resolve_prompt_text(prompt: str | None, prompt_file: str | None) -> str:
    if prompt and prompt_file:
        raise RuntimeError("--prompt 与 --prompt-file 不能同时传入，请只选其一。")
    if prompt_file:
        p = Path(prompt_file).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"提示词文件不存在: {prompt_file}")
        text = p.read_text(encoding="utf-8-sig").strip()
        if not text:
            raise RuntimeError(f"提示词文件为空: {prompt_file}")
        return text
    text = (prompt or "").strip()
    if not text:
        raise RuntimeError("必须提供非空的 --prompt 或 --prompt-file。")
    return text


def cmd_generate(args: argparse.Namespace) -> int:
    raw_prompt = resolve_prompt_text(args.prompt, getattr(args, "prompt_file", None))
    transparent = bool(getattr(args, "transparent", False))
    validate_positive_bounds(
        timeout=args.timeout,
        max_credits=getattr(args, "max_credits", None),
        out_arg=args.out,
    )
    validate_transparent_output_arg(args.out, transparent)
    explicit_project_url = validate_flow_url(args.project_url, flag_name="--project-url", require_segment="/project/")
    prompt_text = prepare_transparent_prompt(raw_prompt, transparent)
    ref_paths = pond_backend.validate_ref_paths(getattr(args, "ref", None), allow_video=False)
    project_refs = list(getattr(args, "project_ref", None) or [])
    if len(ref_paths) + len(project_refs) > MAX_IMAGE_REFS:
        raise RuntimeError(
            f"参考图总数超出 Nano Banana 3 上限（最多 {MAX_IMAGE_REFS} 张，当前 {len(ref_paths) + len(project_refs)} 张）。"
        )
    use_ref_cache = not bool(getattr(args, "no_ref_cache", False))
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    model_label = resolve_model_label(args.model)
    thinking_label = THINKING_MAP.get(args.thinking.lower()) if args.thinking else None
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    flow_home_url = build_flow_home_url(authuser)
    target_project_url = (
        None if args.new_project else (explicit_project_url or load_saved_project_url(cfg.state_file, authuser=authuser))
    )
    t0 = time.monotonic()
    warm_hit = False
    attached_refs: list[dict[str, Any]] = []
    gen_meta: dict[str, Any] = {}
    max_credits = getattr(args, "max_credits", None)
    default_img_ext = ".png" if transparent else ".jpg"

    use_pond, pond_client, _ = _should_use_pond(args.source)
    use_browse, browse_exe, browse_status = (False, None, None) if use_pond else _should_use_browse(args.source)
    try:
        if use_pond and pond_client is not None:
            try:
                project_url, saved_items, mode, warm_hit, attached_refs = pond_backend.generate_via_pond(
                    pond_client,
                    prompt=prompt_text,
                    out_arg=args.out,
                    aspect=args.aspect,
                    aspect_icon=ASPECT_ICON_MAP.get(args.aspect, ""),
                    count=args.count,
                    model_label=model_label,
                    thinking_label=thinking_label,
                    quality=args.quality,
                    quality_label=QUALITY_MENU_MAP[args.quality],
                    desired_project=target_project_url,
                    timeout_s=args.timeout,
                    resolve_output_path_fn=lambda out_a, cnt, idx, sug: resolve_output_path(
                        out_a,
                        cnt,
                        idx,
                        sug,
                        default_ext=".png" if (transparent or str(sug).lower().endswith(".png")) else default_img_ext,
                    ),
                    save_image_to_target_fn=save_image_to_target,
                    save_project_url_fn=lambda sf, pu: save_project_url(sf, pu, authuser=authuser),
                    state_file=cfg.state_file,
                    ref_paths=ref_paths,
                    project_refs=project_refs,
                    use_ref_cache=use_ref_cache,
                    accept_rights=bool(getattr(args, "accept_rights", False)),
                    flow_url=flow_home_url,
                    max_credits=max_credits,
                    meta_out=gen_meta,
                )
            except RuntimeError as exc:
                if "AUTH_REQUIRED" in str(exc):
                    print(str(exc), file=sys.stderr)
                    return 2
                raise
        elif use_browse and browse_exe is not None:
            if ref_paths or project_refs:
                raise RuntimeError(
                    "--ref / --project-ref 参考图上传当前仅支持 Pond 后端（请确认 PondRelay 已连接 Chrome 并使用 --source auto 或 --source pond）。"
                )
            args.prompt = prompt_text
            try:
                project_url, saved_items, mode, warm_hit = _generate_via_browse(
                    cfg,
                    browse_exe,
                    browse_status,
                    args,
                    target_project_url,
                    model_label,
                    thinking_label,
                    flow_home_url=flow_home_url,
                    authuser=authuser,
                )
            except RuntimeError as exc:
                if "AUTH_REQUIRED" in str(exc):
                    print(str(exc), file=sys.stderr)
                    return 2
                raise
        else:
            if ref_paths or project_refs:
                raise RuntimeError(
                    "--ref / --project-ref 参考图上传当前仅支持 Pond 后端（请确认 PondRelay 已连接 Chrome 并使用 --source auto 或 --source pond）。"
                )
            cfg = load_config(args.profile_dir, args.port, require_chrome=True)
            with open_flow_context(cfg, headless=not args.headed, source=args.source) as (_, page, mode):
                try:
                    project_url = open_project_editor(page, target_project_url, flow_url=flow_home_url)
                    save_project_url(cfg.state_file, project_url, authuser=authuser)
                    configure_direct_image_bar(
                        page, args.aspect, args.count, model_label, thinking_label, quality=args.quality
                    )
                    new_srcs = submit_prompt_and_wait(page, prompt_text, args.count, args.timeout)
                    saved_items = download_tile_images(page, project_url, new_srcs, args.out, args.quality)
                except Exception as exc:
                    err_shot = cfg.home_dir / "last_error.png"
                    try:
                        cfg.home_dir.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(err_shot), full_page=False)
                    except Exception:
                        pass
                    if "AUTH_REQUIRED" in str(exc):
                        print(
                            f"{exc} 请确认日常 Chrome 已打开且 OpenCode Browse 扩展在线，或执行 login。",
                            file=sys.stderr,
                        )
                        return 2
                    raise
    finally:
        if pond_client is not None:
            pond_client.close()

    for item in saved_items:
        alpha_info = inspect_saved_image_alpha(Path(item["path"]))
        if alpha_info:
            item.update(alpha_info)

    result = {
        "ok": True,
        "mode": mode,
        "warmHit": warm_hit,
        "projectUrl": project_url,
        "prompt": prompt_text,
        "transparent": transparent,
        "refs": attached_refs,
        "aspect": args.aspect,
        "count": args.count,
        "quality": args.quality,
        "model": gen_meta.get("resolvedModel") or model_label or "default",
        "elapsedSeconds": round(time.monotonic() - t0, 2),
        "outputs": saved_items,
    }
    if "quotedCredits" in gen_meta:
        result["quotedCredits"] = gen_meta["quotedCredits"]
    if "nativeGenerationResolution" in gen_meta:
        result["nativeGenerationResolution"] = gen_meta["nativeGenerationResolution"]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in saved_items:
            alpha_note = (
                f", RGBA alpha={item['transparentPixelRatio']:.1%}" if item.get("hasAlpha") else ""
            )
            print(f"已保存: {item['path']} ({item['width']}x{item['height']}{alpha_note}, {item['bytes']} bytes)")
        ref_note = ""
        if attached_refs:
            hits = sum(1 for r in attached_refs if r.get("cacheHit"))
            ref_note = f" | 参考图: {len(attached_refs)} (缓存命中 {hits})"
        print(f"项目地址: {project_url} | 用时: {result['elapsedSeconds']}s | 模式: {mode} | 热复用: {warm_hit}{ref_note}")
    return 0


def cmd_edit_image(args: argparse.Namespace) -> int:
    list_objects_only = bool(getattr(args, "list_objects", False))
    edit_url_arg = validate_flow_url(getattr(args, "edit_url", None), flag_name="--edit-url", require_segment="/edit/")
    asset_arg = getattr(args, "asset", None)
    image_raw = getattr(args, "image", None)
    targets_given = sum(bool(x) for x in (edit_url_arg, asset_arg, image_raw))
    if targets_given == 0:
        raise RuntimeError(
            "edit-image 必须指定 --image <本地图>、--asset <latest|序号|标题> 或 --edit-url <编辑页URL> 之一。"
        )
    if targets_given > 1:
        raise RuntimeError("--image、--asset 与 --edit-url 请只选其一。")

    local_image_path = pond_backend.validate_ref_paths([image_raw], allow_video=False)[0] if image_raw else None
    transparent = bool(getattr(args, "transparent", False))
    prompt_text = ""
    if not list_objects_only:
        raw_prompt = resolve_prompt_text(args.prompt, getattr(args, "prompt_file", None))
        if not args.out:
            raise RuntimeError("非 --list-objects 模式下必须提供 --out 输出路径。")
        validate_positive_bounds(
            timeout=args.timeout,
            max_credits=getattr(args, "max_credits", None),
            out_arg=args.out,
        )
        validate_transparent_output_arg(args.out, transparent)
        prompt_text = prepare_transparent_prompt(raw_prompt, transparent)
    explicit_project_url = validate_flow_url(args.project_url, flag_name="--project-url", require_segment="/project/")
    ref_paths = pond_backend.validate_ref_paths(getattr(args, "ref", None), allow_video=False)
    project_refs = list(getattr(args, "project_ref", None) or [])
    if len(ref_paths) + len(project_refs) > MAX_IMAGE_REFS:
        raise RuntimeError(
            f"参考图总数超出 Nano Banana 3 上限（最多 {MAX_IMAGE_REFS} 张，当前 {len(ref_paths) + len(project_refs)} 张）。"
        )
    use_ref_cache = not bool(getattr(args, "no_ref_cache", False))
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    model_label = resolve_model_label(args.model)
    thinking_label = THINKING_MAP.get(args.thinking.lower()) if args.thinking else None
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    flow_home_url = build_flow_home_url(authuser)
    target_project_url = explicit_project_url or load_saved_project_url(cfg.state_file, authuser=authuser)
    t0 = time.monotonic()
    edit_meta: dict[str, Any] = {}
    default_img_ext = ".png" if transparent else ".jpg"

    use_pond, pond_client, _ = _should_use_pond("pond" if args.source in ("auto", "pond") else args.source)
    if not use_pond or pond_client is None:
        if pond_client is not None:
            pond_client.close()
        raise RuntimeError(
            "edit-image 当前仅通过 Pond 浏览器扩展执行（请确认 Pond 已连接且传入 --source auto 或 --source pond）。"
        )

    try:
        try:
            edit_url, saved_items, mode, attached_refs = pond_backend.edit_image_via_pond(
                pond_client,
                prompt=prompt_text,
                out_arg=args.out or "",
                edit_url=edit_url_arg,
                asset_selector=asset_arg,
                local_image=local_image_path,
                list_objects_only=list_objects_only,
                select_object=getattr(args, "select", None),
                aspect=args.aspect,
                model_label=model_label,
                thinking_label=thinking_label,
                quality=args.quality,
                quality_label=QUALITY_MENU_MAP[args.quality],
                desired_project=target_project_url,
                timeout_s=args.timeout,
                resolve_output_path_fn=lambda out_a, cnt, idx, sug: resolve_output_path(
                    out_a,
                    cnt,
                    idx,
                    sug,
                    default_ext=".png" if (transparent or str(sug).lower().endswith(".png")) else default_img_ext,
                ),
                save_image_to_target_fn=save_image_to_target,
                save_project_url_fn=lambda sf, pu: save_project_url(sf, pu, authuser=authuser),
                state_file=cfg.state_file,
                ref_paths=ref_paths,
                project_refs=project_refs,
                use_ref_cache=use_ref_cache,
                accept_rights=bool(getattr(args, "accept_rights", False)),
                flow_url=flow_home_url,
                max_credits=getattr(args, "max_credits", None),
                meta_out=edit_meta,
            )
        except RuntimeError as exc:
            if "AUTH_REQUIRED" in str(exc):
                print(str(exc), file=sys.stderr)
                return 2
            raise
    finally:
        pond_client.close()

    if list_objects_only:
        payload = {
            "ok": True,
            "type": "image-edit-objects",
            "mode": mode,
            "editUrl": edit_url,
            "detectedObjects": edit_meta.get("detectedObjects") or [],
            "elapsedSeconds": round(time.monotonic() - t0, 2),
        }
        if "uploadedSource" in edit_meta:
            payload["uploadedSource"] = edit_meta["uploadedSource"]
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            objs = payload["detectedObjects"]
            print(f"编辑页: {edit_url} | 自动识别物体 ({len(objs)} 个): {objs}")
        return 0

    for item in saved_items:
        alpha_info = inspect_saved_image_alpha(Path(item["path"]))
        if alpha_info:
            item.update(alpha_info)

    result: dict[str, Any] = {
        "ok": True,
        "type": "image-edit",
        "mode": mode,
        "editUrl": edit_url,
        "prompt": prompt_text,
        "transparent": transparent,
        "refs": attached_refs,
        "aspect": args.aspect,
        "quality": args.quality,
        "model": edit_meta.get("resolvedModel") or model_label or "default",
        "elapsedSeconds": round(time.monotonic() - t0, 2),
        "outputs": saved_items,
    }
    for k in ("quotedCredits", "nativeGenerationResolution", "historySteps", "detectedObjects", "selectedObject", "uploadedSource"):
        if k in edit_meta:
            result[k] = edit_meta[k]

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in saved_items:
            alpha_note = (
                f", RGBA alpha={item['transparentPixelRatio']:.1%}" if item.get("hasAlpha") else ""
            )
            print(f"已保存编辑结果: {item['path']} ({item['width']}x{item['height']}{alpha_note}, {item['bytes']} bytes)")
        print(f"编辑页: {edit_url} | 历史步数: {edit_meta.get('historySteps', '?')} | 用时: {result['elapsedSeconds']}s")
    return 0


def cmd_list_assets(args: argparse.Namespace) -> int:
    validate_positive_bounds(limit=getattr(args, "limit", 120))
    explicit_project_url = validate_flow_url(args.project_url, flag_name="--project-url", require_segment="/project/")
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    flow_home_url = build_flow_home_url(authuser)
    target_project_url = explicit_project_url or load_saved_project_url(cfg.state_file, authuser=authuser)
    use_pond, pond_client, _ = _should_use_pond("pond" if args.source in ("auto", "pond") else args.source)
    if not use_pond or pond_client is None:
        if pond_client is not None:
            pond_client.close()
        raise RuntimeError("list-assets 仅支持 Pond 后端（请确认 PondRelay 已连接 Chrome）。")
    try:
        try:
            project_url, assets = pond_backend.list_project_assets_via_pond(
                pond_client,
                kind=args.kind,
                desired_project=target_project_url,
                flow_url=flow_home_url,
                limit=getattr(args, "limit", 120),
            )
        except RuntimeError as exc:
            if "AUTH_REQUIRED" in str(exc):
                print(str(exc), file=sys.stderr)
                return 2
            raise
    finally:
        pond_client.close()
    payload = {"ok": True, "projectUrl": project_url, "kind": args.kind, "count": len(assets), "assets": assets}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"项目: {project_url} ({args.kind}, {len(assets)} 项)")
        for a in assets:
            print(f"  [{a.get('index')}] {a.get('text')}")
    return 0


def cmd_generate_video(args: argparse.Namespace) -> int:
    prompt_text = resolve_prompt_text(args.prompt, getattr(args, "prompt_file", None))
    validate_positive_bounds(
        timeout=args.timeout,
        max_credits=getattr(args, "max_credits", None),
        duration=getattr(args, "duration", None),
        out_arg=args.out,
    )
    explicit_project_url = validate_flow_url(args.project_url, flag_name="--project-url", require_segment="/project/")
    ref_paths = pond_backend.validate_ref_paths(getattr(args, "ref", None), allow_video=True)
    project_refs = list(getattr(args, "project_ref", None) or [])
    start_raw = getattr(args, "start_frame", None)
    end_raw = getattr(args, "end_frame", None)
    start_frame = pond_backend.validate_ref_paths([start_raw], allow_video=False)[0] if start_raw else None
    end_frame = pond_backend.validate_ref_paths([end_raw], allow_video=False)[0] if end_raw else None
    if (ref_paths or project_refs) and (start_frame or end_frame):
        raise RuntimeError("--ref/--project-ref (Ingredients 模式) 与 --start-frame/--end-frame (Frames 模式) 不能同时使用。")
    use_ref_cache = not bool(getattr(args, "no_ref_cache", False))
    cfg = load_config(args.profile_dir, args.port, require_chrome=False)
    authuser = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
    flow_home_url = build_flow_home_url(authuser)
    target_project_url = (
        None if args.new_project else (explicit_project_url or load_saved_project_url(cfg.state_file, authuser=authuser))
    )
    t0 = time.monotonic()
    vid_meta: dict[str, Any] = {}
    video_model_label = resolve_video_model_label(args.model)
    duration_s = getattr(args, "duration", None)
    max_credits = getattr(args, "max_credits", None)
    raw_resolution = getattr(args, "resolution", None)
    resolution_explicit = raw_resolution is not None
    effective_resolution = raw_resolution or "720p"

    use_pond, pond_client, _ = _should_use_pond("pond" if args.source in ("auto", "pond") else args.source)
    if not use_pond or pond_client is None:
        if pond_client is not None:
            pond_client.close()
        raise RuntimeError(
            "generate-video 当前仅通过 Pond 浏览器扩展执行（请确认 Pond 已连接且传入 --source auto 或 --source pond）。"
        )

    try:
        try:
            project_url, saved_items, mode, warm_hit, attached_refs = pond_backend.generate_video_via_pond(
                pond_client,
                prompt=prompt_text,
                out_arg=args.out,
                aspect=args.aspect,
                resolution=effective_resolution,
                resolution_explicit=resolution_explicit,
                count=args.count,
                model_label=video_model_label,
                download_quality=args.download_quality,
                desired_project=target_project_url,
                timeout_s=args.timeout,
                resolve_video_output_path_fn=resolve_video_output_path,
                save_project_url_fn=lambda sf, pu: save_project_url(sf, pu, authuser=authuser),
                state_file=cfg.state_file,
                ref_paths=ref_paths,
                project_refs=project_refs,
                start_frame=start_frame,
                end_frame=end_frame,
                use_ref_cache=use_ref_cache,
                accept_rights=bool(getattr(args, "accept_rights", False)),
                flow_url=flow_home_url,
                duration_s=duration_s,
                max_credits=max_credits,
                meta_out=vid_meta,
            )
        except RuntimeError as exc:
            if "AUTH_REQUIRED" in str(exc):
                print(str(exc), file=sys.stderr)
                return 2
            raise
    finally:
        pond_client.close()

    result = {
        "ok": True,
        "type": "video",
        "mode": mode,
        "warmHit": warm_hit,
        "projectUrl": project_url,
        "prompt": prompt_text,
        "refs": attached_refs,
        "aspect": args.aspect,
        "resolution": vid_meta.get("resolvedResolution") or effective_resolution,
        "downloadQuality": args.download_quality,
        "count": args.count,
        "model": vid_meta.get("resolvedModel") or video_model_label or "default",
        "elapsedSeconds": round(time.monotonic() - t0, 2),
        "outputs": saved_items,
    }
    if "quotedCredits" in vid_meta:
        result["quotedCredits"] = vid_meta["quotedCredits"]
    if "durationSeconds" in vid_meta:
        result["configuredDurationSeconds"] = vid_meta["durationSeconds"]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in saved_items:
            print(
                f"已保存视频: {item['path']} ({item['width']}x{item['height']}, "
                f"{item['durationSeconds']}s, {item['bytes']} bytes)"
            )
        ref_note = ""
        if attached_refs:
            hits = sum(1 for r in attached_refs if r.get("cacheHit"))
            ref_note = f" | 参考素材: {len(attached_refs)} (缓存命中 {hits})"
        print(f"项目地址: {project_url} | 用时: {result['elapsedSeconds']}s | 模式: {mode} | 热复用: {warm_hit}{ref_note}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google Flow Chrome automation CLI")
    parser.add_argument(
        "--source",
        choices=("auto", "pond", "browse", "daily", "dedicated"),
        default="auto",
        help="Browser source: pond (local Pond pure-CDP extension), browse (OpenCode Browse), daily, dedicated, or auto",
    )
    parser.add_argument(
        "--authuser",
        type=int,
        default=None,
        help="Google multi-account slot index (/u/<N>/, e.g. 0, 1, 2; or set FLOW_AUTHUSER env)",
    )
    parser.add_argument("--profile-dir", help="Override dedicated Chrome user-data-dir path")
    parser.add_argument("--port", type=int, help="Override dedicated CDP localhost port (default: 9222)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Check login status, remaining credits, and browser readiness")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.add_argument("--headed", action="store_true", help="Show Chrome window")
    p_status.set_defaults(func=cmd_status)

    p_credits = sub.add_parser("credits", help="Read current Flow account credit balance via Pond")
    p_credits.add_argument("--json", action="store_true", help="Output JSON")
    p_credits.set_defaults(func=cmd_credits)

    p_inspect = sub.add_parser("inspect", help="Dump visible controls and screenshot of Flow page")
    p_inspect.add_argument("--url", help="Target Flow URL to inspect (defaults to homepage)")
    p_inspect.add_argument("--out", help="Write JSON inventory to file")
    p_inspect.add_argument("--screenshot", help="Save PNG screenshot to file")
    p_inspect.add_argument("--json", action="store_true", help="Output JSON (default for inspect)")
    p_inspect.add_argument("--headed", action="store_true", help="Show Chrome window")
    p_inspect.set_defaults(func=cmd_inspect)

    p_login = sub.add_parser("login", help="Launch dedicated Chrome with persistent profile for sign-in")
    p_login.add_argument("--exit-on-login", action="store_true", help="Exit CLI immediately once login succeeds")
    p_login.set_defaults(func=cmd_login)

    p_gen = sub.add_parser("generate", help="Generate image(s) with Nano Banana 3 on Google Flow and save to disk")
    p_gen.add_argument("--prompt", help="Image prompt (or use --prompt-file)")
    p_gen.add_argument("--prompt-file", help="Read UTF-8 image prompt from a local file")
    p_gen.add_argument(
        "--ref",
        action="append",
        default=[],
        help="Attach local reference image (repeatable, up to 14 total refs with --project-ref; requires Pond)",
    )
    p_gen.add_argument(
        "--project-ref",
        action="append",
        default=[],
        help="Attach existing Flow project asset without re-upload (e.g. 'image:cat', 'image:0'; requires Pond)",
    )
    p_gen.add_argument(
        "--no-ref-cache",
        action="store_true",
        help="Force re-uploading --ref images instead of reusing content-hash matches in the Flow project",
    )
    p_gen.add_argument(
        "--accept-rights",
        action="store_true",
        help="Auto-click single-use 'I agree' if Flow shows a media upload rights confirmation dialog",
    )
    p_gen.add_argument(
        "--transparent",
        action="store_true",
        help="Request Nano Banana 3 native RGBA transparent PNG (rejects .jpg output and reports alpha ratio)",
    )
    p_gen.add_argument("--out", required=True, help="Target image output path or directory")
    p_gen.add_argument("--aspect", choices=ASPECT_CHOICES, default="1:1", help="Aspect ratio (all 14 Flow ratios supported)")
    p_gen.add_argument("--count", type=int, choices=(1, 2, 3, 4), default=1, help="Number of outputs")
    p_gen.add_argument(
        "--model",
        default=DEFAULT_IMAGE_MODEL,
        help="Image model: 3 (default, Nano Banana 3), current, or a newer Flow model display name",
    )
    p_gen.add_argument("--thinking", choices=("low", "medium", "high"), help="Thinking level (Nano Banana 3)")
    p_gen.add_argument(
        "--quality",
        choices=IMAGE_QUALITY_CHOICES,
        default="2k",
        help="Resolution: 1k, 2k (default, native 2K on Nano Banana 3), 4k, or 8k (chunked lossless stream on Ultra)",
    )
    p_gen.add_argument("--project-url", help="Reuse an explicit Flow project URL")
    p_gen.add_argument("--new-project", action="store_true", help="Force creating a brand-new Flow project")
    p_gen.add_argument("--max-credits", type=int, default=None, help="Fail closed if quoted credits exceed this cap")
    p_gen.add_argument("--timeout", type=int, default=120, help="Generation timeout in seconds")
    p_gen.add_argument("--headed", action="store_true", help="Show Chrome window (dedicated mode)")
    p_gen.add_argument("--json", action="store_true", help="Output JSON summary")
    p_gen.set_defaults(func=cmd_generate)

    p_edit = sub.add_parser(
        "edit-image",
        help="Perform multi-turn in-place image editing on Google Flow's Nano Banana 3 stage editor via Pond",
    )
    p_edit.add_argument(
        "--image",
        help="Local image file path to silently upload (content-hash cached) and open directly in Flow's stage editor",
    )
    p_edit.add_argument("--edit-url", help="Direct Flow /edit/<id> URL to continue editing")
    p_edit.add_argument(
        "--asset",
        help="Target existing image in the project grid by 'latest', 0-based index, or title substring",
    )
    p_edit.add_argument(
        "--list-objects",
        action="store_true",
        help="Read-only (0 credits): open the image in Flow's editor and list auto-segmented objects (button.segment-box) + editUrl",
    )
    p_edit.add_argument(
        "--select",
        help="Optional Nano Banana 3 auto-segmented object label to isolate before editing (matches button.segment-box)",
    )
    p_edit.add_argument("--prompt", help="Edit instruction (what to change; or use --prompt-file)")
    p_edit.add_argument("--prompt-file", help="Read UTF-8 edit instruction from a local file")
    p_edit.add_argument(
        "--ref",
        action="append",
        default=[],
        help="Attach extra local reference image(s) inside the editor (repeatable)",
    )
    p_edit.add_argument(
        "--project-ref",
        action="append",
        default=[],
        help="Attach extra existing project asset(s) inside the editor (repeatable)",
    )
    p_edit.add_argument("--no-ref-cache", action="store_true", help="Force re-uploading --image / --ref images")
    p_edit.add_argument("--accept-rights", action="store_true", help="Auto-click single-use 'I agree' if prompted")
    p_edit.add_argument(
        "--transparent",
        action="store_true",
        help="Preserve/request native RGBA transparent PNG output (rejects .jpg)",
    )
    p_edit.add_argument("--out", help="Target edited image output path or directory (required unless --list-objects)")
    p_edit.add_argument(
        "--aspect",
        choices=EDIT_ASPECT_CHOICES,
        default="original",
        help="Output aspect ratio: original (default, preserve exact ratio) or any of the 14 Flow ratios",
    )
    p_edit.add_argument(
        "--model",
        default=DEFAULT_IMAGE_MODEL,
        help="Image model: 3 (default, Nano Banana 3), current, or a newer Flow model display name",
    )
    p_edit.add_argument("--thinking", choices=("low", "medium", "high"), help="Thinking level (Nano Banana 3)")
    p_edit.add_argument(
        "--quality",
        choices=IMAGE_QUALITY_CHOICES,
        default="2k",
        help="Resolution: 1k, 2k (default, native 2K), 4k, or 8k",
    )
    p_edit.add_argument("--project-url", help="Target Flow project URL when locating --asset")
    p_edit.add_argument("--max-credits", type=int, default=None, help="Fail closed if quoted credits exceed this cap")
    p_edit.add_argument("--timeout", type=int, default=150, help="Edit generation timeout in seconds")
    p_edit.add_argument("--json", action="store_true", help="Output JSON summary")
    p_edit.set_defaults(func=cmd_edit_image)

    p_assets = sub.add_parser("list-assets", help="List existing assets in the current Flow project library via Pond")
    p_assets.add_argument("--kind", choices=("all", "video", "image", "upload"), default="all", help="Filter asset tab")
    p_assets.add_argument("--project-url", help="Target Flow project URL (defaults to saved project)")
    p_assets.add_argument("--limit", type=int, default=120, help="Maximum assets to collect while scrolling")
    p_assets.add_argument("--json", action="store_true", help="Output JSON")
    p_assets.set_defaults(func=cmd_list_assets)

    p_vid = sub.add_parser("generate-video", help="Generate video(s) on Google Flow via Pond and save to disk")
    p_vid.add_argument("--prompt", help="Video prompt (or use --prompt-file)")
    p_vid.add_argument("--prompt-file", help="Read UTF-8 video prompt from a local file")
    p_vid.add_argument(
        "--ref",
        action="append",
        default=[],
        help="Attach local reference image/video ingredient in Ingredients mode (repeatable: --ref a.png --ref b.mp4)",
    )
    p_vid.add_argument(
        "--project-ref",
        action="append",
        default=[],
        help="Attach existing Flow project asset without re-upload (e.g. 'video:Anime girl', 'video:4', 'image:ref_abc')",
    )
    p_vid.add_argument(
        "--start-frame",
        help="Attach first-frame image in Video Frames mode (mutually exclusive with --ref; pair with --end-frame for seamless loops)",
    )
    p_vid.add_argument(
        "--end-frame",
        help="Attach last-frame image in Video Frames mode (mutually exclusive with --ref; pass same file as --start-frame to loop)",
    )
    p_vid.add_argument(
        "--no-ref-cache",
        action="store_true",
        help="Force re-uploading --ref media instead of reusing content-hash matches in the Flow project",
    )
    p_vid.add_argument(
        "--accept-rights",
        action="store_true",
        help="Auto-click single-use 'I agree' when Flow shows 'Rights to use this video' upload dialog",
    )
    p_vid.add_argument("--out", required=True, help="Target MP4/GIF output path or directory")
    p_vid.add_argument("--aspect", choices=VIDEO_ASPECT_CHOICES, default="16:9", help="Video aspect ratio")
    p_vid.add_argument(
        "--resolution",
        choices=VIDEO_RESOLUTION_CHOICES,
        default=None,
        help="Generation resolution (360p or 720p; defaults to 720p on models that expose resolution radios)",
    )
    p_vid.add_argument("--count", type=int, choices=(1, 2, 3, 4), default=1, help="Number of video outputs")
    p_vid.add_argument(
        "--model",
        default=DEFAULT_VIDEO_MODEL,
        help="Video model: omni-1.2 (default, Omni 1.2 Flash), current, or a newer Flow model display name",
    )
    p_vid.add_argument("--duration", type=int, default=None, help="Target clip length in seconds (e.g. 3..15 for Omni 1.2 Flash)")
    p_vid.add_argument("--max-credits", type=int, default=None, help="Fail closed if quoted credits exceed this cap")
    p_vid.add_argument(
        "--download-quality",
        choices=VIDEO_DOWNLOAD_CHOICES,
        default="720p",
        help="Export quality: 360p (original for 360p gen), 720p (default), 1080p, 4k, or gif (270p)",
    )
    p_vid.add_argument("--project-url", help="Reuse an explicit Flow project URL")
    p_vid.add_argument("--new-project", action="store_true", help="Force creating a brand-new Flow project")
    p_vid.add_argument("--timeout", type=int, default=240, help="Generation timeout in seconds")
    p_vid.add_argument("--json", action="store_true", help="Output JSON summary")
    p_vid.set_defaults(func=cmd_generate_video)

    def cmd_account(args: argparse.Namespace) -> int:
        cfg = load_config(args.profile_dir, args.port, require_chrome=False)
        action = getattr(args, "account_action", "show")
        if action == "set":
            raw_slot = str(getattr(args, "slot", "")).strip().lower()
            if raw_slot in ("default", "reset", "none", "auto"):
                save_default_authuser(cfg.state_file, None)
            elif raw_slot.isdigit():
                save_default_authuser(cfg.state_file, int(raw_slot))
            else:
                raise RuntimeError("账号槽位必须是非负整数（如 0、1、2）或 'default'。")
        saved_slot = load_saved_authuser(cfg.state_file)
        effective = resolve_authuser(getattr(args, "authuser", None), state_file=cfg.state_file)
        projects_by_user: dict[str, Any] = {}
        if cfg.state_file.is_file():
            try:
                projects_by_user = dict(json.loads(cfg.state_file.read_text(encoding="utf-8")).get("projectsByUser") or {})
            except (OSError, json.JSONDecodeError):
                projects_by_user = {}
        payload = {
            "ok": True,
            "action": action,
            "savedDefaultAuthuser": saved_slot,
            "envAuthuser": os.environ.get("FLOW_AUTHUSER", "").strip() or None,
            "effectiveAuthuser": effective,
            "flowHomeUrl": build_flow_home_url(effective),
            "projectsByUser": projects_by_user,
            "stateFile": str(cfg.state_file),
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            slot_label = f"/u/{effective}/" if effective is not None else "browser default (/u/0/)"
            print(f"Google Flow active account: {slot_label} -> {payload['flowHomeUrl']}")
        return 0

    p_acc = sub.add_parser("account", help="Inspect or switch the default Google multi-account /u/<N>/ slot")
    acc_sub = p_acc.add_subparsers(dest="account_action", required=True)
    p_acc_show = acc_sub.add_parser("show", help="Show active Google account slot and cached projects per slot")
    p_acc_show.add_argument("--json", action="store_true", help="Output JSON")
    p_acc_show.set_defaults(func=cmd_account)
    p_acc_set = acc_sub.add_parser("set", help="Persist default Google account slot (0, 1, 2... or 'default')")
    p_acc_set.add_argument("slot", help="Non-negative account index (0, 1, 2...) or 'default' to clear")
    p_acc_set.add_argument("--json", action="store_true", help="Output JSON")
    p_acc_set.set_defaults(func=cmd_account)

    return parser


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (RuntimeError, FileNotFoundError, TimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
