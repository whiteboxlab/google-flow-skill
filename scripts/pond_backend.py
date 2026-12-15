from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

IMAGE_REF_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heif", ".heic"}
VIDEO_REF_EXTS = IMAGE_REF_EXTS | {".mp4", ".m4v", ".mov", ".3gp", ".avi"}

FLOW_URL = "https://flow.google.com"
POND_SESSION_NAME = "pond-flow"
POND_TASK_NAME = "PondRelay"
DEFAULT_POND_PORT = 19816

HYDRATED_FLOW_SELECTOR = (
    'button[aria-label="Settings trigger"], '
    'button:has-text("New project"), '
    'a[href*="accounts"], '
    'button:has-text("Create with Flow"), '
    'button:has-text("使用 Google Flow 创建"), '
    'input[type="email"], '
    'input[type="password"]'
)

VIDEO_DOWNLOAD_TOKEN_MAP = {
    "gif": "270p",
    "360p": "360p",
    "720p": "720p",
    "1080p": "1080p",
    "4k": "4K",
}

_CREDIT_QUOTE_RE = re.compile(r"Generating\s+will\s+use\s+(\d+)\s+credits?", re.IGNORECASE)
_DURATION_SEC_RE = re.compile(r"\b(\d+)\s*Sec\b", re.IGNORECASE)
_FLOW_PROJECT_URL_RE = re.compile(
    r"flow\.google\.com/(?:u/(\d+)/)?project/([^/?#]+)", re.IGNORECASE
)
_FLOW_PROJECT_SUBROUTE_RE = re.compile(
    r"flow\.google\.com/(?:u/\d+/)?project/[^/?#]+/[^?#]+", re.IGNORECASE
)
_FLOW_HOME_SLOT_RE = re.compile(r"flow\.google\.com/u/(\d+)(?:/|$)", re.IGNORECASE)
_MODEL_BADGE_RE = re.compile(r"\b(leaving\s+[a-z]{3,9}\s+\d+|new|beta|preview|deprecated)\b.*$", re.IGNORECASE)
_NON_API_ASSET_RE = re.compile(
    r"(/asb/|\.(?:png|jpe?g|webp|gif|mp4|webm|svg|ico|css|js|woff2?|map)(?:\?|$)|gstatic\.com|googleusercontent\.com)",
    re.IGNORECASE,
)
_API_URL_RE = re.compile(r"(batchexecute|aisandbox|/upload/|/v1/|labs\.google)", re.IGNORECASE)


def resolve_pond_port() -> int:
    raw = os.environ.get("POND_PORT", "").strip()
    if raw.isdigit():
        val = int(raw)
        if 1 <= val <= 65535:
            return val
    return DEFAULT_POND_PORT


def resolve_pond_home_candidates() -> list[Path]:
    """Return candidate Pond data directories ordered by precedence."""
    candidates: list[Path] = []
    env_home = os.environ.get("POND_HOME", "").strip()
    if env_home:
        candidates.append(Path(env_home).expanduser())
    candidates.append(Path.home() / ".pond")
    dedup: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup


def load_pond_token() -> tuple[str | None, Path | None]:
    """Find the active Pond relay bearer token from candidate POND_HOME locations."""
    for home in resolve_pond_home_candidates():
        tok_path = home / "relay.token"
        if tok_path.is_file():
            try:
                tok = tok_path.read_text(encoding="utf-8").strip()
                if tok:
                    return tok, home
            except OSError:
                continue
    return None, None


class PondHttpClient:
    """Zero-dependency HTTP Keep-Alive client for the local Pond relay (127.0.0.1)."""

    def __init__(self, port: int | None = None, token: str | None = None) -> None:
        self.port = port if port is not None else resolve_pond_port()
        if token is not None:
            self.token = token
            self.pond_home: Path | None = None
        else:
            tok, home = load_pond_token()
            self.token = tok or ""
            self.pond_home = home
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None

    def __enter__(self) -> PondHttpClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the persistent loopback connection if open."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except OSError:
                    pass
                self._conn = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _drop_conn_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _ensure_conn_locked(self, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        reused = self._conn is not None and self._conn.sock is not None
        if self._conn is None:
            self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        else:
            self._conn.timeout = timeout
            if self._conn.sock is not None:
                try:
                    self._conn.sock.settimeout(timeout)
                except OSError:
                    self._drop_conn_locked()
                    self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
                    reused = False
        if self._conn.sock is None:
            self._conn.connect()
            self._configure_nodelay(self._conn)
        return self._conn, reused

    def _configure_nodelay(self, conn: http.client.HTTPConnection) -> None:
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if not self.token:
            raise RuntimeError("未找到 Pond relay.token，请先初始化或启动 Pond 中继。")
        body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        with self._lock:
            for attempt in range(2):
                req_t0 = time.monotonic()
                reused = False
                try:
                    conn, reused = self._ensure_conn_locked(timeout)
                    conn.request(method, path, body=body_bytes, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    if resp.will_close:
                        self._drop_conn_locked()
                    if resp.status >= 400:
                        try:
                            parsed = json.loads(raw)
                            if isinstance(parsed, dict) and parsed.get("error"):
                                raise RuntimeError(str(parsed["error"]))
                        except json.JSONDecodeError:
                            pass
                        raise RuntimeError(f"Pond HTTP {resp.status}: {raw[:300]}")
                    return json.loads(raw) if raw.strip() else {}
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                ) as exc:
                    self._drop_conn_locked()
                    # Only auto-retry stale Keep-Alive EOF (immediate failure or idempotent GET);
                    # never blindly re-submit a slow POST /api/cmd mid-execution.
                    elapsed = time.monotonic() - req_t0
                    if reused and attempt == 0 and (method == "GET" or elapsed < 0.5):
                        continue
                    raise RuntimeError(f"无法连接本地 Pond 中继 ({self.base_url}): {exc}") from exc
                except http.client.HTTPException as exc:
                    self._drop_conn_locked()
                    raise RuntimeError(f"Pond HTTP 协议异常 ({self.base_url}): {exc}") from exc
                except (TimeoutError, OSError) as exc:
                    self._drop_conn_locked()
                    raise RuntimeError(f"无法连接本地 Pond 中继 ({self.base_url}): {exc}") from exc
        raise RuntimeError(f"无法连接本地 Pond 中继 ({self.base_url})")

    def status(self, timeout: float = 1.5) -> dict[str, Any] | None:
        if not self.token:
            return None
        try:
            return self._request_json("GET", "/api/status", timeout=timeout)
        except RuntimeError:
            return None

    def ensure_ready(self, auto_wake: bool = True, wait_browser_secs: float = 6.0) -> dict[str, Any] | None:
        st = self.status()
        if st and st.get("relay_running") and (st.get("browsers") or []):
            return st

        if not st and auto_wake and os.name == "nt" and shutil.which("schtasks"):
            try:
                subprocess.run(
                    ["schtasks", "/Run", "/TN", POND_TASK_NAME],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None

        deadline = time.monotonic() + wait_browser_secs
        while time.monotonic() < deadline:
            if not self.token:
                tok, home = load_pond_token()
                if tok:
                    self.token = tok
                    self.pond_home = home
            st = self.status()
            if st and st.get("relay_running") and (st.get("browsers") or []):
                return st
            time.sleep(0.25)
        return self.status()

    def call_cmd(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout_ms: int = 30_000,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "method": method,
            "params": params or {},
            "timeout_ms": timeout_ms,
        }
        http_timeout = max(5.0, timeout_ms / 1000.0 + 10.0)
        resp = self._request_json("POST", "/api/cmd", payload=body, timeout=http_timeout)
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or f"Pond command '{method}' failed"))
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000) -> Any:
        res = self.call_cmd(
            "eval",
            {
                "session": POND_SESSION_NAME,
                "value": expr,
                "world": "main" if main_world else "isolated",
            },
            timeout_ms=timeout_ms,
        )
        return res.get("value")

    def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
        self.call_cmd(
            "wait",
            {"session": POND_SESSION_NAME, "target": target, "timeout_ms": timeout_ms},
            timeout_ms=timeout_ms + 5_000,
        )

    def click(self, target: str, timeout_ms: int = 15_000) -> None:
        self.call_cmd(
            "click",
            {"session": POND_SESSION_NAME, "target": target, "timeout_ms": timeout_ms},
            timeout_ms=timeout_ms + 5_000,
        )

    def batch(self, steps: list[dict[str, Any]], timeout_ms: int = 60_000) -> list[dict[str, Any]]:
        """Execute up to 50 steps per Pond relay roundtrip, returning step records."""
        if not steps:
            return []
        all_results: list[dict[str, Any]] = []
        for idx in range(0, len(steps), 50):
            chunk = steps[idx : idx + 50]
            res = self.call_cmd(
                "batch",
                {"session": POND_SESSION_NAME, "steps": chunk},
                timeout_ms=timeout_ms,
            )
            part = res.get("results")
            if isinstance(part, list):
                all_results.extend(x for x in part if isinstance(x, dict))
        return all_results


def run_batch_via_pond(
    client: Any,
    steps: list[dict[str, Any]],
    *,
    timeout_ms: int = 60_000,
) -> list[dict[str, Any]]:
    """Run Pond `batch` steps in one hop when supported, falling back cleanly for mocks."""
    if not steps:
        return []
    batch_fn = getattr(client, "batch", None)
    if callable(batch_fn):
        return batch_fn(steps, timeout_ms=timeout_ms)

    out: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        action = str(step.get("action") or "")
        if action == "eval":
            val = client.eval_expr(
                str(step.get("value") or ""),
                main_world=(step.get("world") == "main"),
                timeout_ms=int(step.get("timeout_ms") or 20_000),
            )
            res: Any = {"value": val}
        elif action == "click":
            client.click(str(step.get("target") or ""), timeout_ms=int(step.get("timeout_ms") or 15_000))
            res = {"ok": True}
        elif action == "wait":
            client.wait_for(str(step.get("target") or ""), timeout_ms=int(step.get("timeout_ms") or 15_000))
            res = {"ready": True}
        else:
            params = {k: v for k, v in step.items() if k != "action"}
            params.setdefault("session", POND_SESSION_NAME)
            res = client.call_cmd(action, params, timeout_ms=int(step.get("timeout_ms") or 30_000))
        out.append({"step": idx, "action": action, "result": res})
    return out


# ---------------------------------------------------------------------------
# Pure Parsers, Budget Guards, Network Classification & Media Integrity Checks
# ---------------------------------------------------------------------------


def _is_zero_balance_frame(items: list[Any]) -> bool:
    """Match Google Flow JSPB's omitted-zero `nzlxg` payload shape."""
    if len(items) < 7 or items[0] is not None or items[5] is not None:
        return False
    return (
        (items[1] is None or (isinstance(items[1], int) and not isinstance(items[1], bool)))
        and isinstance(items[2], int)
        and not isinstance(items[2], bool)
        and isinstance(items[3], int)
        and not isinstance(items[3], bool)
        and isinstance(items[6], list)
    )


def parse_nzlxg_credits(raw_text: str) -> int:
    """Extract the integer credit balance from a Google `batchexecute` `nzlxg` response."""
    text = (raw_text or "").strip()
    if text.startswith(")]}'"):
        text = text[4:].lstrip()
    if not text:
        raise ValueError("UNEXPECTED_CREDITS_PAYLOAD: empty batchexecute response")

    payload_str: str | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("["):
            continue
        try:
            outer = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(outer, list):
            continue
        for entry in outer:
            if (
                isinstance(entry, list)
                and len(entry) >= 3
                and entry[0] == "wrb.fr"
                and entry[1] == "nzlxg"
                and isinstance(entry[2], str)
            ):
                payload_str = entry[2]
                break
        if payload_str is not None:
            break

    if payload_str is None:
        raise ValueError("UNEXPECTED_CREDITS_PAYLOAD: missing 'nzlxg' wrb.fr frame")

    try:
        items = json.loads(payload_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"UNEXPECTED_CREDITS_PAYLOAD: malformed nzlxg JSON ({exc})") from exc

    if not isinstance(items, list) or not items:
        raise ValueError("UNEXPECTED_CREDITS_PAYLOAD: nzlxg payload must be a non-empty list")

    val = items[0]
    if val is None and _is_zero_balance_frame(items):
        return 0
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"UNEXPECTED_CREDITS_PAYLOAD: invalid balance field {val!r}")
    return val


def parse_credit_quote(panel_text: str) -> int | None:
    """Parse 'Generating will use N credits' from Flow's settings overlay text."""
    if not panel_text:
        return None
    m = _CREDIT_QUOTE_RE.search(panel_text)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def enforce_credit_cap(
    quoted: int | None,
    max_credits: int | None,
    *,
    route: str = "flow",
) -> int | None:
    """Fail closed before submit when `--max-credits` is set and quote is missing or over cap."""
    if max_credits is None:
        return quoted
    if isinstance(max_credits, bool) or max_credits < 0:
        raise RuntimeError("--max-credits 必须是非负整数。")
    if quoted is None:
        raise RuntimeError(
            f"CREDIT_CAP_EXCEEDED ({route}): 无法从设置面板读取本次预计消耗积分，"
            f"已拦截提交（--max-credits={max_credits}，0 扣费）。"
        )
    if quoted > max_credits:
        raise RuntimeError(
            f"CREDIT_CAP_EXCEEDED ({route}): 本次预计消耗 {quoted} credits，"
            f"超过预算上限 --max-credits={max_credits}，已在提交前拦截（0 扣费）。"
        )
    return quoted


def _is_flow_api_url(url: str) -> bool:
    """Return True if url looks like a Flow API/RPC endpoint rather than a static CDN asset."""
    text = (url or "").strip()
    if not text:
        return True
    if _NON_API_ASSET_RE.search(text):
        return False
    return bool(_API_URL_RE.search(text))


def _normalize_model_name(raw: str) -> str:
    """Strip emoji, arrow icons, and deprecation badges ('Leaving Dec 8') for exact model matching."""
    text = re.sub(r"\barrow_drop_down\b", "", str(raw or ""), flags=re.IGNORECASE)
    text = _MODEL_BADGE_RE.sub("", text)
    text = re.sub(r"^[^A-Za-z0-9]+", "", text.strip())
    return re.sub(r"\s+", " ", text).strip()


def _extract_flow_slot_and_project(url: str) -> tuple[int, str | None]:
    """Return (authuser_slot_default_0, project_id_or_None) for canonical Flow URL comparison."""
    text = (url or "").strip()
    m_proj = _FLOW_PROJECT_URL_RE.search(text)
    if m_proj:
        slot = int(m_proj.group(1)) if m_proj.group(1) is not None else 0
        return slot, m_proj.group(2)
    m_slot = _FLOW_HOME_SLOT_RE.search(text)
    slot = int(m_slot.group(1)) if m_slot else 0
    return slot, None


def _is_flow_project_subroute(url: str) -> bool:
    """Return True if url is on a project subpage like /edit/..., /tools, or /trash (not the main composer grid)."""
    return bool(_FLOW_PROJECT_SUBROUTE_RE.search((url or "").strip()))


def _flow_urls_match_project(existing_url: str, desired_project: str) -> bool:
    """Match two Flow project URLs even when Google strips '/u/0/' on redirect."""
    if not existing_url or not desired_project:
        return False
    if "flow.google.com" not in existing_url.lower():
        return False
    slot_a, proj_a = _extract_flow_slot_and_project(existing_url)
    slot_b, proj_b = _extract_flow_slot_and_project(desired_project)
    if proj_a and proj_b:
        return slot_a == slot_b and proj_a == proj_b
    return existing_url.startswith(desired_project)


def _flow_urls_match_home(existing_url: str, target_flow_url: str | None) -> bool:
    """Match an existing Flow tab against an optional /u/<N>/ target home URL without breaking /u/0/."""
    low = (existing_url or "").lower()
    if "flow.google.com" not in low:
        return False
    if target_flow_url is None:
        return True
    slot_existing, _ = _extract_flow_slot_and_project(existing_url)
    slot_target, _ = _extract_flow_slot_and_project(target_flow_url)
    return slot_existing == slot_target


def _find_session_tab_url(tabs_res: dict[str, Any], session_name: str = POND_SESSION_NAME) -> str:
    """Extract the URL belonging to `session_name` from Pond tabs_list (avoiding cross-session tab collisions)."""
    tabs = (tabs_res or {}).get("tabs") or []
    dict_tabs = [t for t in tabs if isinstance(t, dict)]
    if not dict_tabs:
        return ""
    for t in dict_tabs:
        if t.get("session") == session_name:
            return str(t.get("url") or "")
    # Compatibility fallback for unit-test mocks that omit the 'session' field
    if all("session" not in t for t in dict_tabs):
        return str(dict_tabs[0].get("url") or "")
    return ""


def classify_network_failure(events: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Inspect captured Flow fetch/XHR error events and return (code, diagnostic) if fatal."""
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        status = int(ev.get("status") or 0)
        body = str(ev.get("body") or "")
        url = str(ev.get("url") or "")
        upper_body = body.upper()

        if "PUBLIC_ERROR_UNUSUAL_ACTIVITY" in upper_body or "UNUSUAL_ACTIVITY" in upper_body:
            return (
                "WAF_UNUSUAL_ACTIVITY",
                "WAF_UNUSUAL_ACTIVITY: Google Flow 风控拦截了本次请求（异常活动检测，通常不扣积分）。"
                "请暂停重试、等待 30-60 分钟冷却或切换 --authuser 账号槽位后再试。",
            )
        if any(tok in upper_body for tok in ("INSUFFICIENT_CREDITS", "NOT_ENOUGH_CREDITS", "QUOTA_EXCEEDED")):
            return (
                "QUOTA_EXCEEDED",
                "QUOTA_EXCEEDED: Google Flow 积分或每日模型配额不足，请运行 `credits` 检查余量。",
            )
        if status == 403 and "/upload/" in url.lower() and "does not have access to project" in body.lower():
            return (
                "SCOTTY_VIDEO_UPLOAD_403",
                f"SCOTTY_VIDEO_UPLOAD_403: Flow 网页视频上传接口 ({url}) 返回 403。",
            )
        if (status == 429 and _is_flow_api_url(url)) or "RESOURCE_EXHAUSTED" in upper_body or "RATE_LIMIT" in upper_body:
            return (
                "RATE_LIMITED",
                f"RATE_LIMITED: Google Flow 触发频率或模型配额限流 (HTTP {status or 429})，请稍后重试或切换模型。",
            )
        if status == 403 and _is_flow_api_url(url):
            return (
                "FLOW_FORBIDDEN",
                f"FLOW_FORBIDDEN: Google Flow 接口返回 HTTP 403 ({url[:120]})，请检查登录态或项目权限。",
            )
    return None


def validate_downloaded_media_bytes(raw: bytes, expected_kind: str) -> None:
    """Reject empty payloads, HTML error redirects, or corrupt binaries before writing output."""
    if not raw:
        raise RuntimeError(f"INVALID_MEDIA_PAYLOAD: 下载到的 {expected_kind} 载荷为空 (0 bytes)。")

    head = raw[:512].lstrip()
    lower_head = head[:96].lower()
    if (
        lower_head.startswith((b"<!doctype", b"<html", b"<head", b"{", b"["))
        or b"accounts.google.com" in head.lower()
    ):
        preview = head[:160].decode("utf-8", errors="replace").replace("\n", " ")
        raise RuntimeError(
            f"INVALID_MEDIA_PAYLOAD: Flow 下载返回了网页/JSON 错误而非 {expected_kind} 媒体文件: {preview}"
        )

    if expected_kind == "image":
        ok = (
            raw.startswith(b"\xff\xd8\xff")
            or raw.startswith(b"\x89PNG\r\n\x1a\n")
            or (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
            or raw.startswith((b"GIF87a", b"GIF89a"))
        )
        if not ok:
            raise RuntimeError(
                f"INVALID_MEDIA_PAYLOAD: 图片文件头校验失败（前 16 字节: {raw[:16].hex()}）。"
            )
    elif expected_kind == "video":
        ok = (
            (len(raw) >= 12 and raw[4:8] == b"ftyp")
            or b"ftyp" in raw[:32]
            or raw.startswith(b"\x1a\x45\xdf\xa3")
            or raw.startswith((b"GIF87a", b"GIF89a"))
        )
        if not ok:
            raise RuntimeError(
                f"INVALID_MEDIA_PAYLOAD: 视频/GIF 文件头校验失败（前 16 字节: {raw[:16].hex()}）。"
            )


def _asb_base_url(src: str) -> str:
    """Strip Flow CDN dynamic resize suffixes like '=s1600-rw' for stable tile matching."""
    text = str(src or "").strip()
    if "/asb/" in text and "=" in text:
        return text.split("=", 1)[0]
    return text


def _item_asb_bases(item: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for f in ("key", "imgSrc", "vidSrc", "src"):
        val = str(item.get(f) or "").strip()
        if val:
            out.add(_asb_base_url(val))
    return out


def _diff_new_video_tiles(
    before_items: list[dict[str, Any]],
    before_srcs: set[str],
    cur_list: list[dict[str, Any]],
    count: int,
) -> list[dict[str, Any]]:
    """Return genuinely new prepended video tiles above the first surviving pre-existing anchor."""
    if not before_items:
        return cur_list[: max(1, count)]

    before_bases = {_asb_base_url(s) for s in before_srcs if s}
    for it in before_items:
        before_bases.update(_item_asb_bases(it))

    anchor_cur_idx: int | None = None
    anchor_before_idx: int | None = None
    for idx, item in enumerate(cur_list):
        bases = _item_asb_bases(item)
        if bases and (bases & before_bases):
            anchor_cur_idx = idx
            for b_idx, b_item in enumerate(before_items):
                if bases & _item_asb_bases(b_item):
                    anchor_before_idx = b_idx
                    break
            break

    if anchor_cur_idx is None:
        return []

    head = list(cur_list[:anchor_cur_idx])
    if not head:
        return []

    expected_above = before_items[: (anchor_before_idx or 0)]
    if expected_above:
        title_budget: dict[str, int] = {}
        for old in expected_above:
            t = str(old.get("title") or "")
            if t:
                title_budget[t] = title_budget.get(t, 0) + 1
        trimmed_rev: list[dict[str, Any]] = []
        for item in reversed(head):
            t = str(item.get("title") or "")
            if t and title_budget.get(t, 0) > 0:
                title_budget[t] -= 1
                continue
            trimmed_rev.append(item)
        head = list(reversed(trimmed_rev))

    return head[: max(1, count)]


def _diff_new_image_tiles(
    before_srcs: list[str],
    cur_srcs: list[str],
    count: int,
) -> list[str]:
    """Return newly prepended image tile URLs above the first surviving pre-existing anchor."""
    before_bases = {_asb_base_url(s) for s in before_srcs if s}
    if not before_bases:
        dedup: list[str] = []
        seen: set[str] = set()
        for s in cur_srcs:
            b = _asb_base_url(s)
            if b and b not in seen:
                seen.add(b)
                dedup.append(s)
        return dedup[: max(1, count)]

    prepended: list[str] = []
    seen_new: set[str] = set()
    hit_anchor = False
    for s in cur_srcs:
        b = _asb_base_url(s)
        if not b:
            continue
        if b in before_bases:
            hit_anchor = True
            break
        if b not in seen_new:
            seen_new.add(b)
            prepended.append(s)

    if not hit_anchor:
        return []
    return prepended[: max(1, count)]


def is_pond_connected(status: dict[str, Any] | None) -> bool:
    return bool(status and status.get("relay_running") and (status.get("browsers") or []))


def file_sha256_prefix(path: Path, length: int = 8) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()[:length]


def build_ref_upload_name(path: Path, sha_prefix: str | None = None) -> tuple[str, str]:
    """Return (unique_token, staged_filename) with hash prefix first so UI ellipsis never hides it."""
    digest = sha_prefix if sha_prefix is not None else file_sha256_prefix(path, 8)
    token = f"ref_{digest}"
    raw_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", path.stem).strip("_") or "asset"
    short_stem = raw_stem[:16].rstrip("_") or "asset"
    ext = path.suffix.lower() or ".png"
    return token, f"{token}_{short_stem}{ext}"


def validate_ref_paths(refs: list[str] | None, *, allow_video: bool = False) -> list[Path]:
    """Validate local reference file paths before touching the browser."""
    allowed = VIDEO_REF_EXTS if allow_video else IMAGE_REF_EXTS
    out: list[Path] = []
    for raw in refs or []:
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"参考文件不存在: {raw}")
        if not p.is_file():
            raise RuntimeError(f"参考路径不是文件: {raw}")
        if p.stat().st_size <= 0:
            raise RuntimeError(f"参考文件为空 (0 bytes): {raw}")
        if p.suffix.lower() not in allowed:
            raise RuntimeError(
                f"不支持的参考文件格式 '{p.suffix}' ({p.name})；支持: {', '.join(sorted(allowed))}"
            )
        try:
            head = p.read_bytes()[:128].lstrip().lower()
        except OSError as exc:
            raise RuntimeError(f"无法读取参考文件: {raw} ({exc})") from exc
        if head.startswith((b"<!doctype", b"<html", b"<head", b'{"error"', b'{"message"')):
            raise RuntimeError(
                f"INVALID_REF_FILE: 参考文件 '{p.name}' 内容实为 HTML/JSON 错误载荷，而非有效媒体文件。"
            )
        out.append(p)
    return out


FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES = 3_500_000


def _stage_ref_file(src: Path, dst_dir: Path, staged_name: str) -> Path:
    """Stage a reference file for Pond upload, auto-optimizing oversized (>3.5MB) images to avoid Flow's ~4MB upload stall."""
    dst = dst_dir / staged_name
    if dst.exists():
        return dst

    ext = src.suffix.lower()
    if ext in IMAGE_REF_EXTS and src.stat().st_size > FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES:
        try:
            from PIL import Image

            with Image.open(src) as img:
                has_real_alpha = False
                if img.mode in ("RGBA", "LA", "PA"):
                    rgba = img.convert("RGBA")
                    extrema = rgba.getchannel("A").getextrema()
                    has_real_alpha = bool(extrema and extrema[0] < 250)
                elif "transparency" in img.info:
                    has_real_alpha = True

                if not has_real_alpha:
                    jpg_dst = dst.with_suffix(".jpg")
                    rgb = img.convert("RGB")
                    for q, max_side in ((94, None), (90, None), (86, 2048), (82, 1600)):
                        candidate = rgb
                        if max_side and max(candidate.size) > max_side:
                            candidate = candidate.copy()
                            candidate.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                        candidate.save(jpg_dst, format="JPEG", quality=q, subsampling=0 if q >= 90 else 2)
                        if jpg_dst.stat().st_size <= FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES:
                            return jpg_dst
                    return jpg_dst
                else:
                    png_dst = dst.with_suffix(".png")
                    rgba = img.convert("RGBA")
                    for max_side in (None, 1600, 1280, 1024):
                        candidate = rgba
                        if max_side and max(candidate.size) > max_side:
                            candidate = candidate.copy()
                            candidate.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                        candidate.save(png_dst, format="PNG", optimize=True, compress_level=9)
                        if png_dst.stat().st_size <= FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES:
                            return png_dst
                    return png_dst
        except Exception:
            pass

    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)
    return dst


def parse_project_ref_spec(raw: str) -> tuple[str, str]:
    """Parse --project-ref value like 'video:6', 'video:Anime girl', or 'ref_abc' -> (tab_kind, selector)."""
    s = (raw or "").strip()
    if not s:
        raise RuntimeError("--project-ref 不能为空。")
    m = re.match(r"^(all|video|videos|image|images|upload|uploads)\s*:\s*(.+)$", s, flags=re.IGNORECASE)
    if m:
        kind = m.group(1).lower().rstrip("s")
        if kind == "al":
            kind = "all"
        return kind, m.group(2).strip()
    return "all", s


# ---------------------------------------------------------------------------
# Adaptive DOM / Overlay / Asset Interaction Helpers
# ---------------------------------------------------------------------------


def _close_overlay_if_open(client: Any) -> None:
    overlay_sel = (
        "Boolean(document.querySelector('.cdk-overlay-backdrop, "
        ".cdk-overlay-container button.asset-item, "
        ".cdk-overlay-container input[aria-label=\"Search assets\"], "
        ".cdk-overlay-container button[role=\"radio\"], "
        ".cdk-overlay-container [role=\"menuitem\"]'))"
    )
    for attempt in range(3):
        if not bool(client.eval_expr(overlay_sel)):
            return
        if attempt < 2:
            try:
                client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
            except RuntimeError:
                pass
            time.sleep(0.1)
        else:
            client.eval_expr(
                "(() => { if (document.querySelector('mat-dialog-container')) return; "
                "const bd = document.querySelector('.cdk-overlay-backdrop'); if (bd) bd.click(); })()"
            )
            time.sleep(0.1)


def _count_ingredient_chips(client: Any) -> int:
    val = client.eval_expr(
        "document.querySelectorAll('button[aria-label=\"Ingredient\"].chip-container, "
        "button[aria-label=\"Ingredient\"]').length"
    )
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def clear_prompt_and_refs_via_pond(client: Any) -> None:
    """Clear any leftover prompt text and Ingredient chips cleanly in minimal roundtrips."""
    _close_overlay_if_open(client)
    state = client.eval_expr(
        "(() => { "
        "const b = document.querySelector('button[aria-label=\"Clear prompt\"]'); "
        "const hasClear = Boolean(b && !b.disabled && b.getBoundingClientRect().width > 0); "
        "if (hasClear) b.click(); "
        "const chips = Array.from(document.querySelectorAll('button[aria-label=\"Ingredient\"]')); "
        "for (const chip of chips) { "
        "  const sub = chip.querySelector('[aria-label*=\"Remove\" i], [aria-label*=\"Delete\" i], mat-icon, .cancel'); "
        "  (sub || chip).click(); "
        "} "
        "return { clickedClear: hasClear, clickedChips: chips.length, "
        "  remaining: document.querySelectorAll('button[aria-label=\"Ingredient\"].chip-container, button[aria-label=\"Ingredient\"]').length }; "
        "})()"
    )
    if isinstance(state, dict) and int(state.get("remaining") or 0) == 0:
        if state.get("clickedClear") or int(state.get("clickedChips") or 0) > 0:
            time.sleep(0.08)
        return

    # Fallback loop for strict Angular mock clients or deferred chip unmounts
    for _ in range(12):
        cnt = _count_ingredient_chips(client)
        if cnt <= 0:
            break
        removed = bool(
            client.eval_expr(
                "(() => { "
                "const chip = document.querySelector('button[aria-label=\"Ingredient\"]'); "
                "if (!chip) return false; "
                "const sub = chip.querySelector('[aria-label*=\"Remove\" i], [aria-label*=\"Delete\" i], mat-icon, .cancel'); "
                "(sub || chip).click(); "
                "return true; "
                "})()"
            )
        )
        if not removed:
            break
        time.sleep(0.08)


def _open_ingredients_overlay(client: Any) -> None:
    already = bool(
        client.eval_expr(
            "Boolean(document.querySelector('.cdk-overlay-container input[aria-label=\"Search assets\"]'))"
        )
    )
    if already:
        return
    run_batch_via_pond(
        client,
        [
            {"action": "wait", "target": 'button[aria-label="Add ingredients to the prompt box"]', "timeout_ms": 10_000},
            {"action": "click", "target": 'button[aria-label="Add ingredients to the prompt box"]', "timeout_ms": 10_000},
            {
                "action": "wait",
                "target": (
                    '.cdk-overlay-container input[aria-label="Search assets"], '
                    '.cdk-overlay-container button:has-text("Upload media")'
                ),
                "timeout_ms": 10_000,
            },
        ],
        timeout_ms=25_000,
    )
    time.sleep(0.08)


def _select_overlay_tab(client: Any, tab_kind: str) -> None:
    """Switch the Flow Ingredients overlay left tab ('all', 'image', 'video', 'upload')."""
    label_map = {
        "all": "All",
        "image": "Images",
        "images": "Images",
        "video": "Videos",
        "videos": "Videos",
        "upload": "Uploads",
        "uploads": "Uploads",
    }
    target_label = label_map.get(tab_kind.lower(), "All")
    client.eval_expr(
        f"""(() => {{
            const ov = document.querySelector('.cdk-overlay-container');
            if (!ov) return false;
            const navs = Array.from(ov.querySelectorAll('mat-list-item[role="tab"], [role="tab"]'));
            const hit = navs.find(el => new RegExp('\\\\b' + {json.dumps(target_label)} + '$', 'i').test((el.innerText || '').trim().replace(/\\s+/g, ' ')));
            if (hit) {{ hit.click(); return true; }}
            return false;
        }})()"""
    )
    time.sleep(0.15)


def _set_overlay_search(client: Any, query: str) -> None:
    client.eval_expr(
        f"""(() => {{
            const inp = document.querySelector('.cdk-overlay-container input[aria-label="Search assets"]');
            if (!inp) return false;
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
            if (setter) setter.call(inp, {json.dumps(query)});
            else inp.value = {json.dumps(query)};
            inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
            inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
            return true;
        }})()"""
    )
    time.sleep(0.18)


def _scan_overlay_items(client: Any) -> list[dict[str, Any]]:
    raw = client.eval_expr(
        "Array.from(document.querySelectorAll('.cdk-overlay-container button.asset-item')).map((b, i) => { "
        "const img = b.querySelector('img'); const vid = b.querySelector('video'); "
        "return { "
        "index: i, "
        "text: (b.innerText || '').trim().replace(/\\s+/g, ' '), "
        "disabled: Boolean(b.disabled), "
        "mediaSrc: (img && (img.currentSrc || img.src)) || (vid && (vid.currentSrc || vid.src)) || '' "
        "}; })"
    )
    return [x for x in (raw if isinstance(raw, list) else []) if isinstance(x, dict)]


def _match_ready_asset_in_items(items: list[dict[str, Any]], token: str) -> int | None:
    needle = token.lower()
    for idx, item in enumerate(items):
        txt = str(item.get("text") or "")
        low = txt.lower()
        if (
            needle in low
            and not low.startswith("uploading")
            and "uploading " not in low
            and not item.get("disabled")
        ):
            return idx
    return None


def _find_ready_asset_index(client: Any, token: str) -> int | None:
    return _match_ready_asset_in_items(_scan_overlay_items(client), token)


def _click_detail_add_to_prompt_if_visible(client: Any) -> bool:
    """Click '.detail-add-to-prompt-btn' via fast DOM eval (~8ms vs ~3.14s Pond click), keeping mock compatibility."""
    res = client.eval_expr(
        "(() => { const b = document.querySelector('.cdk-overlay-container button.detail-add-to-prompt-btn'); "
        "if (!b || b.disabled || b.getBoundingClientRect().width <= 0) return false; "
        "b.click(); return 'clicked'; })()"
    )
    if res == "clicked":
        return True
    if res:
        try:
            client.click(".cdk-overlay-container button.detail-add-to-prompt-btn", timeout_ms=5_000)
            return True
        except RuntimeError:
            return False
    return False


def _select_and_attach_asset(client: Any, token: str, expected_after: int) -> None:
    _open_ingredients_overlay(client)
    _select_overlay_tab(client, "all")
    hit_idx = _find_ready_asset_index(client, token)
    if hit_idx is None:
        _set_overlay_search(client, token)
        for _ in range(8):
            hit_idx = _find_ready_asset_index(client, token)
            if hit_idx is not None:
                break
            time.sleep(0.18)
    if hit_idx is None:
        _set_overlay_search(client, "")
        hit_idx = _find_ready_asset_index(client, token)
    if hit_idx is None:
        raise RuntimeError(f"在 Flow 资产库中未找到已上传的参考图: {token}")

    clicked = bool(
        client.eval_expr(
            f"(() => {{ const list = document.querySelectorAll('.cdk-overlay-container button.asset-item'); "
            f"const el = list[{hit_idx}]; if (!el) return false; el.click(); return true; }})()"
        )
    )
    if not clicked:
        raise RuntimeError(f"无法点击 Flow 参考图条目: {token}")

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if _count_ingredient_chips(client) >= expected_after:
            return
        _click_detail_add_to_prompt_if_visible(client)
        time.sleep(0.1)

    cur = _count_ingredient_chips(client)
    if cur < expected_after:
        raise RuntimeError(f"挂载参考图 {token} 失败（期望 {expected_after} 个 Ingredient chip，实际 {cur} 个）。")


def _handle_upload_rights_dialog(client: Any, *, accept_rights: bool) -> bool:
    """Detect Flow's 'Rights to use this video/media' dialog; click single-use 'I agree' only if accept_rights=True."""
    dlg = client.eval_expr(
        r"""(() => {
            const ds = Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]'));
            for (const d of ds) {
                const txt = (d.innerText || '').trim();
                if (/rights to use/i.test(txt)) {
                    const btns = Array.from(d.querySelectorAll('button')).map(b => (b.innerText || '').trim());
                    return { found: true, title: txt.split('\n')[0] || 'Rights to use', btns };
                }
            }
            return { found: false };
        })()"""
    )
    if not (isinstance(dlg, dict) and dlg.get("found")):
        return False
    if not accept_rights:
        client.eval_expr(
            r"""(() => {
                const d = Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]'))
                    .find(x => /rights to use/i.test(x.innerText || ''));
                const cancel = d && Array.from(d.querySelectorAll('button'))
                    .find(b => /^cancel$/i.test((b.innerText || '').trim()));
                if (cancel) cancel.click();
            })()"""
        )
        raise RuntimeError(
            f"RIGHTS_DIALOG_REQUIRED: Flow 弹出使用权确认框 ({dlg.get('title')})；"
            "请确认你拥有上传素材使用权后加 --accept-rights 重试（仅点单次 'I agree'），或在 Flow 页面手动确认。"
        )
    clicked = bool(
        client.eval_expr(
            r"""(() => {
                const d = Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]'))
                    .find(x => /rights to use/i.test(x.innerText || ''));
                if (!d) return false;
                const btn = Array.from(d.querySelectorAll('button'))
                    .find(b => /^i agree$/i.test((b.innerText || '').trim()) && !b.disabled);
                if (!btn) return false;
                btn.click();
                return true;
            })()"""
        )
    )
    if clicked:
        time.sleep(0.35)
    return clicked


def _ensure_assets_uploaded_via_pond(
    client: Any,
    paths: list[Path],
    *,
    open_overlay_fn: Any,
    use_cache: bool = True,
    upload_timeout_s: int = 120,
    accept_rights: bool = False,
) -> list[dict[str, Any]]:
    """Ensure local image/video files exist in the Flow project's media picker via content-hash naming."""
    specs: list[dict[str, Any]] = []
    for p in paths:
        token, staged_name = build_ref_upload_name(p)
        specs.append({"path": p, "token": token, "stagedName": staged_name, "cacheHit": False})

    missing_indices: list[int] = []
    if use_cache:
        open_overlay_fn()
        _select_overlay_tab(client, "all")
        # Fast path: scan mounted items once before issuing per-token search queries.
        initial_items = _scan_overlay_items(client)
        need_search: list[int] = []
        for i, sp in enumerate(specs):
            if _match_ready_asset_in_items(initial_items, sp["token"]) is not None:
                sp["cacheHit"] = True
            else:
                need_search.append(i)
        if need_search:
            for i in need_search:
                sp = specs[i]
                _set_overlay_search(client, sp["token"])
                if _find_ready_asset_index(client, sp["token"]) is not None:
                    sp["cacheHit"] = True
                else:
                    missing_indices.append(i)
            _set_overlay_search(client, "")
    else:
        missing_indices = list(range(len(specs)))

    if missing_indices:
        with tempfile.TemporaryDirectory(prefix="pond_flow_refs_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            upload_files: list[str] = []
            seen_tokens: set[str] = set()
            unique_missing_tokens: list[str] = []
            for i in missing_indices:
                sp = specs[i]
                if sp["token"] in seen_tokens:
                    continue
                seen_tokens.add(sp["token"])
                unique_missing_tokens.append(sp["token"])
                staged = _stage_ref_file(sp["path"], tmp_root, sp["stagedName"])
                upload_files.append(str(staged))

            open_overlay_fn()
            client.eval_expr(
                r"""(() => {
                    if (!window.__flowOrigInputClick) {
                        window.__flowOrigInputClick = HTMLInputElement.prototype.click;
                    }
                    window.__flowCapturedInputs = 0;
                    window.__flowUploadErrors = [];
                    if (!window.__flowOrigXhrOpen) {
                        window.__flowOrigXhrOpen = XMLHttpRequest.prototype.open;
                        XMLHttpRequest.prototype.open = function(m, u, ...rest) {
                            this.__pondUploadUrl = String(u || '');
                            this.addEventListener('loadend', () => {
                                if (/\/upload\/v1\/flow\/upload\//i.test(this.__pondUploadUrl) && this.status >= 400) {
                                    window.__flowUploadErrors.push({
                                        status: this.status,
                                        url: this.__pondUploadUrl.slice(0, 200),
                                        body: String(this.responseText || '').slice(0, 240),
                                    });
                                }
                            });
                            return window.__flowOrigXhrOpen.call(this, m, u, ...rest);
                        };
                    }
                    HTMLInputElement.prototype.click = function(...args) {
                        if (this && this.type === 'file') {
                            this.setAttribute('data-pond-flow-upload', String(window.__flowCapturedInputs++));
                            if (!this.isConnected) {
                                this.style.position = 'fixed';
                                this.style.left = '-9999px';
                                this.style.opacity = '0';
                                document.body.appendChild(this);
                                this.setAttribute('data-pond-flow-attached', '1');
                            }
                            return;
                        }
                        return window.__flowOrigInputClick.apply(this, args);
                    };
                    if (window.showOpenFilePicker && !window.__flowOrigPicker) {
                        window.__flowOrigPicker = window.showOpenFilePicker;
                        window.showOpenFilePicker = async () => {
                            throw new DOMException('Blocked native picker for Pond upload', 'AbortError');
                        };
                    }
                    return true;
                })()""",
                main_world=True,
            )
            try:
                client.click('.cdk-overlay-container button:has-text("Upload media")', timeout_ms=10_000)
                captured_cnt = 0
                for _ in range(10):
                    captured_cnt = int(client.eval_expr("window.__flowCapturedInputs || 0", main_world=True) or 0)
                    if captured_cnt > 0:
                        break
                    time.sleep(0.08)
                if captured_cnt <= 0:
                    raise RuntimeError("点击 Flow 'Upload media' 后未捕获到 <input type=\"file\">，页面 UI 可能已变更。")
                client.call_cmd(
                    "upload",
                    {
                        "session": POND_SESSION_NAME,
                        "target": 'input[data-pond-flow-upload="0"]',
                        "files": upload_files,
                    },
                    timeout_ms=30_000,
                )
            finally:
                client.eval_expr(
                    r"""(() => {
                        if (window.__flowOrigInputClick) {
                            HTMLInputElement.prototype.click = window.__flowOrigInputClick;
                            delete window.__flowOrigInputClick;
                        }
                        if (window.__flowOrigPicker) {
                            window.showOpenFilePicker = window.__flowOrigPicker;
                            delete window.__flowOrigPicker;
                        }
                        for (const el of document.querySelectorAll('input[data-pond-flow-attached="1"]')) el.remove();
                        for (const el of document.querySelectorAll('input[data-pond-flow-upload]')) {
                            el.removeAttribute('data-pond-flow-upload');
                        }
                    })()""",
                    main_world=True,
                )

            total_wait = max(upload_timeout_s, 45 * len(unique_missing_tokens))
            deadline = time.monotonic() + total_wait
            pending = set(unique_missing_tokens)
            try:
                while pending and time.monotonic() < deadline:
                    up_errs = client.eval_expr("window.__flowUploadErrors || []", main_world=True)
                    if isinstance(up_errs, list) and up_errs:
                        e0 = up_errs[0] if isinstance(up_errs[0], dict) else {}
                        st_code = e0.get("status")
                        body_txt = str(e0.get("body") or "")
                        if st_code == 403 and "does not have access to project" in body_txt.lower():
                            raise RuntimeError(
                                f"SCOTTY_VIDEO_UPLOAD_403: Flow 网页视频上传接口 ({e0.get('url')}) 返回 403 ({body_txt})。"
                                "原因：Google Flow 网页端视频上传 XHR 漏带 /u/<N>/ 多账号槽位前缀，在次级账号下会被服务端按主账号校验拒收。"
                                "解决：引用同项目内已生成视频请改用 --project-ref \"video:<标题或序号>\"（零上传秒挂）；"
                                "若需上传外部本地 MP4，请在独立 Chrome Profile（/u/0/）下执行。"
                            )
                        raise RuntimeError(f"Flow 素材上传接口失败 (HTTP {st_code}): {body_txt}")
                    if _handle_upload_rights_dialog(client, accept_rights=accept_rights):
                        continue
                    snack_errs = client.eval_expr(
                        "Array.from(document.querySelectorAll('[role=\"alert\"], .mat-mdc-snack-bar-label, simple-snack-bar'))"
                        ".map(e => (e.innerText || '').trim()).filter(t => /too large|failed|error|unable|unsupported|exceed/i.test(t)).slice(0, 2)"
                    )
                    if isinstance(snack_errs, list) and snack_errs:
                        raise RuntimeError(f"FLOW_UPLOAD_REJECTED: Flow 页面拒绝上传素材: {'; '.join(str(x) for x in snack_errs)}")
                    open_overlay_fn()
                    _select_overlay_tab(client, "all")
                    items_now = _scan_overlay_items(client)
                    done_now = [tok for tok in list(pending) if _match_ready_asset_in_items(items_now, tok) is not None]
                    for tok in done_now:
                        pending.discard(tok)
                    if pending:
                        time.sleep(0.45)
            finally:
                client.eval_expr(
                    r"""(() => {
                        if (window.__flowOrigXhrOpen) {
                            XMLHttpRequest.prototype.open = window.__flowOrigXhrOpen;
                            delete window.__flowOrigXhrOpen;
                        }
                        delete window.__flowUploadErrors;
                    })()""",
                    main_world=True,
                )
            if pending:
                raise TimeoutError(f"等待参考素材上传到 Flow 超时 (>{total_wait}s)，未就绪: {', '.join(sorted(pending))}")
        time.sleep(0.25)
    return specs


def _navigate_flow_and_wait(
    client: Any,
    url: str,
    *,
    wait_selector: str = HYDRATED_FLOW_SELECTOR,
    timeout_ms: int = 45_000,
) -> dict[str, Any]:
    """Navigate to a Flow URL and wait for hydration in one Pond hop when supported."""
    try:
        res = client.call_cmd(
            "navigate",
            {
                "session": POND_SESSION_NAME,
                "url": url,
                "wait_until": "domcontentloaded",
                "wait_for": wait_selector,
            },
            timeout_ms=timeout_ms,
        )
        return res if isinstance(res, dict) else {}
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "wait_for" in msg or "waiting for visible" in msg:
            return {}
        raise


def list_project_assets_via_pond(
    client: Any,
    *,
    kind: str = "all",
    desired_project: str | None = None,
    flow_url: str = FLOW_URL,
    limit: int = 120,
) -> tuple[str, list[dict[str, Any]]]:
    """List ready assets inside the current Flow project's Ingredients picker, scrolling virtualized lists."""
    tabs_res = client.call_cmd("tabs_list", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
    existing_url = _find_session_tab_url(tabs_res)
    if not (desired_project and _flow_urls_match_project(existing_url, desired_project) and "/edit/" not in existing_url):
        nav_url = desired_project or flow_url
        _navigate_flow_and_wait(
            client,
            nav_url,
            wait_selector=(
                'button[aria-label="Settings trigger"], button[aria-label="Add ingredients to the prompt box"], '
                'button:has-text("New project"), a[href*="accounts"], button:has-text("Create with Flow")'
            ),
            timeout_ms=45_000,
        )
    cur_url = str(client.eval_expr("location.href") or "")
    low_url = cur_url.lower()
    if "accounts.google.com" in low_url or "/about" in low_url:
        raise RuntimeError(f"AUTH_REQUIRED: 日常 Chrome 中未登录 Google Flow ({cur_url})。")
    if "/project/" not in low_url:
        raise RuntimeError(
            f"当前页面不在 Flow 项目内 ({cur_url})，无法列出素材库；请传入 --project-url 或先运行一次 generate 创建/缓存项目。"
        )
    _open_ingredients_overlay(client)
    _select_overlay_tab(client, kind)

    collected: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    stagnant = 0
    for _ in range(12):
        batch = _scan_overlay_items(client)
        added = 0
        for item in batch:
            txt = str(item.get("text") or "")
            if not txt:
                continue
            media_src = _asb_base_url(str(item.get("mediaSrc") or ""))
            dedup_key = f"{media_src}|{txt}" if media_src else txt
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            collected.append({"index": len(collected), "text": txt, "disabled": bool(item.get("disabled"))})
            added += 1
            if len(collected) >= max(1, limit):
                break
        if len(collected) >= max(1, limit):
            break
        scrolled = bool(
            client.eval_expr(
                """(() => {
                    const ov = document.querySelector('.cdk-overlay-container');
                    if (!ov) return false;
                    const first = ov.querySelector('button.asset-item');
                    let p = first ? first.parentElement : ov;
                    while (p && p !== document.body) {
                        if (p.scrollHeight > p.clientHeight + 20) {
                            const prev = p.scrollTop;
                            p.scrollTop = Math.min(p.scrollHeight, prev + Math.max(300, Math.round(p.clientHeight * 0.85)));
                            return p.scrollTop > prev + 2;
                        }
                        p = p.parentElement;
                    }
                    return false;
                })()"""
            )
        )
        if not scrolled and added == 0:
            break
        stagnant = 0 if added > 0 else stagnant + 1
        if stagnant >= 2:
            break
        time.sleep(0.12)

    _close_overlay_if_open(client)
    return cur_url, collected


def attach_project_refs_via_pond(
    client: Any,
    project_refs: list[str],
    *,
    starting_chips: int | None = None,
) -> list[dict[str, Any]]:
    """Attach existing Flow project Video/Image assets directly from the Ingredients overlay (zero upload)."""
    if not project_refs:
        return []

    attached: list[dict[str, Any]] = []
    cur_chips = _count_ingredient_chips(client) if starting_chips is None else starting_chips

    for raw_spec in project_refs:
        tab_kind, selector = parse_project_ref_spec(raw_spec)
        _open_ingredients_overlay(client)
        _select_overlay_tab(client, tab_kind)
        if not selector.isdigit():
            _set_overlay_search(client, selector)
        else:
            _set_overlay_search(client, "")

        items = _scan_overlay_items(client)
        hit_idx: int | None = None
        hit_text = ""

        if selector.isdigit():
            want = int(selector)
            if 0 <= want < len(items) and not items[want].get("disabled"):
                hit_idx = want
                hit_text = str(items[want].get("text") or "")
        else:
            needle = selector.lower()
            for idx, it in enumerate(items):
                txt = str(it.get("text") or "")
                low = txt.lower()
                if needle in low and not low.startswith("uploading") and not it.get("disabled"):
                    hit_idx = idx
                    hit_text = txt
                    break
            if hit_idx is None:
                _set_overlay_search(client, "")
                items = _scan_overlay_items(client)
                for idx, it in enumerate(items):
                    txt = str(it.get("text") or "")
                    low = txt.lower()
                    if needle in low and not low.startswith("uploading") and not it.get("disabled"):
                        hit_idx = idx
                        hit_text = txt
                        break

        if hit_idx is None:
            _close_overlay_if_open(client)
            raise RuntimeError(f"在 Flow 项目素材库 ({tab_kind}) 中未找到匹配项: {raw_spec}")

        expected_after = cur_chips + 1
        clicked = bool(
            client.eval_expr(
                f"(() => {{ const list = document.querySelectorAll('.cdk-overlay-container button.asset-item'); "
                f"const el = list[{hit_idx}]; if (!el) return false; el.click(); return true; }})()"
            )
        )
        if not clicked:
            raise RuntimeError(f"无法点击 Flow 项目素材条目: {raw_spec}")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _count_ingredient_chips(client) >= expected_after:
                break
            _click_detail_add_to_prompt_if_visible(client)
            time.sleep(0.1)

        cur_chips = _count_ingredient_chips(client)
        if cur_chips < expected_after:
            raise RuntimeError(
                f"挂载 Flow 项目素材 '{raw_spec}' 失败（期望 {expected_after} 个 Ingredient chip，实际 {cur_chips} 个）。"
            )
        _close_overlay_if_open(client)
        attached.append(
            {
                "projectRef": raw_spec,
                "kind": tab_kind,
                "assetName": hit_text,
                "cacheHit": True,
            }
        )

    return attached


def attach_refs_via_pond(
    client: Any,
    ref_paths: list[Path],
    *,
    use_cache: bool = True,
    upload_timeout_s: int = 90,
    accept_rights: bool = False,
    starting_chips: int | None = None,
) -> list[dict[str, Any]]:
    """Silently upload (zero OS dialog, content-hash cached) and attach local reference files to Flow prompt box."""
    if not ref_paths:
        return []

    base_chips = _count_ingredient_chips(client) if starting_chips is None else starting_chips
    specs = _ensure_assets_uploaded_via_pond(
        client,
        ref_paths,
        open_overlay_fn=lambda: _open_ingredients_overlay(client),
        use_cache=use_cache,
        upload_timeout_s=upload_timeout_s,
        accept_rights=accept_rights,
    )

    for idx, sp in enumerate(specs, start=1):
        _select_and_attach_asset(client, sp["token"], expected_after=base_chips + idx)

    _close_overlay_if_open(client)
    final_chips = _count_ingredient_chips(client)
    if final_chips != base_chips + len(specs):
        raise RuntimeError(f"参考图挂载数量异常：期望 {base_chips + len(specs)} 个，实际 {final_chips} 个。")

    return [
        {
            "path": str(sp["path"]),
            "assetName": sp["stagedName"],
            "token": sp["token"],
            "cacheHit": bool(sp["cacheHit"]),
        }
        for sp in specs
    ]


def attach_video_frames_via_pond(
    client: Any,
    *,
    start_frame: Path | None,
    end_frame: Path | None,
    use_cache: bool = True,
    upload_timeout_s: int = 120,
    accept_rights: bool = False,
) -> list[dict[str, Any]]:
    """Attach Start and/or End frame image(s) when Video composer is in 'Frames' mode."""
    slots: list[tuple[str, Path]] = []
    if start_frame is not None:
        slots.append(("Start", start_frame))
    if end_frame is not None:
        slots.append(("End", end_frame))
    if not slots:
        return []

    def open_slot_overlay(slot_label: str) -> None:
        already = bool(
            client.eval_expr(
                "Boolean(document.querySelector('.cdk-overlay-container input[aria-label=\"Search assets\"]'))"
            )
        )
        if already:
            return
        sel = f'button.empty-chip:has-text("{slot_label}"), button:has-text("{slot_label}")'
        run_batch_via_pond(
            client,
            [
                {"action": "wait", "target": sel, "timeout_ms": 10_000},
                {"action": "click", "target": sel, "timeout_ms": 10_000},
                {
                    "action": "wait",
                    "target": (
                        '.cdk-overlay-container input[aria-label="Search assets"], '
                        '.cdk-overlay-container button:has-text("Upload media")'
                    ),
                    "timeout_ms": 10_000,
                },
            ],
            timeout_ms=25_000,
        )
        time.sleep(0.08)

    first_slot = slots[0][0]
    specs = _ensure_assets_uploaded_via_pond(
        client,
        [p for _, p in slots],
        open_overlay_fn=lambda: open_slot_overlay(first_slot),
        use_cache=use_cache,
        upload_timeout_s=upload_timeout_s,
        accept_rights=accept_rights,
    )
    _close_overlay_if_open(client)

    results: list[dict[str, Any]] = []
    for (slot_label, _), sp in zip(slots, specs):
        open_slot_overlay(slot_label)
        hit_idx = _find_ready_asset_index(client, sp["token"])
        if hit_idx is None:
            _set_overlay_search(client, sp["token"])
            for _ in range(8):
                hit_idx = _find_ready_asset_index(client, sp["token"])
                if hit_idx is not None:
                    break
                time.sleep(0.18)
        if hit_idx is None:
            _set_overlay_search(client, "")
            hit_idx = _find_ready_asset_index(client, sp["token"])
        if hit_idx is None:
            raise RuntimeError(f"在 Flow 资产库中未找到 {slot_label} 帧参考图: {sp['token']}")

        client.eval_expr(
            f"(() => {{ const list = document.querySelectorAll('.cdk-overlay-container button.asset-item'); "
            f"const el = list[{hit_idx}]; if (el) el.click(); return Boolean(el); }})()"
        )
        deadline = time.monotonic() + 3.0
        attached = False
        while time.monotonic() < deadline:
            still_empty = bool(
                client.eval_expr(
                    f"Array.from(document.querySelectorAll('button.empty-chip')).some("
                    f"b => (b.innerText || '').trim() === {json.dumps(slot_label)})"
                )
            )
            if not still_empty:
                attached = True
                break
            _click_detail_add_to_prompt_if_visible(client)
            time.sleep(0.1)
        if not attached:
            raise RuntimeError(f"挂载视频 {slot_label} 帧参考图失败 ({sp['stagedName']})。")
        _close_overlay_if_open(client)
        results.append(
            {
                "role": slot_label.lower() + "_frame",
                "path": str(sp["path"]),
                "assetName": sp["stagedName"],
                "token": sp["token"],
                "cacheHit": bool(sp["cacheHit"]),
            }
        )
    return results


# ---------------------------------------------------------------------------
# Credits, Status, Inspect, and Shared Project Preparation
# ---------------------------------------------------------------------------


def _extract_account_label_via_pond(client: Any) -> str:
    raw = client.eval_expr(
        "(() => { const els = Array.from(document.querySelectorAll('button, a')); "
        "for (const e of els) { const a = (e.getAttribute('aria-label') || '').trim(); "
        "if (a.includes('@') || a.startsWith('Google Account:')) return a.replace(/\\s+/g, ' '); } "
        "return ''; })()"
    )
    return str(raw or "").strip()


def fetch_credits_via_pond(
    client: Any,
    *,
    flow_url: str = FLOW_URL,
    navigate_if_needed: bool = False,
) -> dict[str, Any]:
    """Read Flow credit balance via same-origin `batchexecute` RPC `nzlxg` inside the browser tab."""
    if navigate_if_needed:
        tabs_res = client.call_cmd("tabs_list", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
        existing_url = _find_session_tab_url(tabs_res)
        if not _flow_urls_match_home(existing_url, flow_url if flow_url != FLOW_URL else None):
            _navigate_flow_and_wait(client, flow_url)

    res = client.eval_expr(
        """(async () => {
            const wiz = window.WIZ_global_data || {};
            const at = wiz.SNlM0e || '';
            const sid = wiz.FdrFJe || '';
            const bl = wiz.cfb2h || '';
            const uPrefix = (location.pathname.match(/^(\\/u\\/\\d+)(?:\\/|$)/) || ['', ''])[1];
            let account = '';
            for (const e of document.querySelectorAll('button, a')) {
                const a = (e.getAttribute('aria-label') || '').trim();
                if (a.includes('@') || a.startsWith('Google Account:')) {
                    account = a.replace(/\\s+/g, ' ');
                    break;
                }
            }
            if (!at) {
                return { ok: false, reason: 'NO_WIZ_TOKEN', url: location.href, account };
            }
            const body = new URLSearchParams({
                'f.req': JSON.stringify([[['nzlxg', '[]', null, 'generic']]]),
                at,
            });
            const q = new URLSearchParams({
                rpcids: 'nzlxg',
                'source-path': location.pathname,
                ...(sid ? { 'f.sid': sid } : {}),
                ...(bl ? { bl } : {}),
                hl: 'en',
                rt: 'c',
            });
            const resp = await fetch(`${uPrefix}/_/AiSandboxAngularFrontend/data/batchexecute?${q.toString()}`, {
                method: 'POST',
                headers: { 'content-type': 'application/x-www-form-urlencoded;charset=UTF-8' },
                body: body.toString(),
                credentials: 'include',
            });
            const text = await resp.text();
            return { ok: true, status: resp.status, text, url: location.href, account };
        })()""",
        main_world=True,
        timeout_ms=20_000,
    )
    if not isinstance(res, dict):
        raise RuntimeError("CREDITS_READ_FAILED: 浏览器未返回有效的积分响应。")
    url = str(res.get("url") or "")
    if "accounts.google.com" in url.lower() or "/about" in url.lower():
        raise RuntimeError(f"AUTH_REQUIRED: 日常 Chrome 中未登录 Google Flow ({url})。")
    if not res.get("ok"):
        raise RuntimeError(f"CREDITS_READ_FAILED: 页面未就绪 ({res.get('reason')})。")
    status_code = int(res.get("status") or 0)
    if status_code == 429:
        raise RuntimeError("RATE_LIMITED: 查询 Flow 积分触发 HTTP 429 限流，请稍后再试。")
    if status_code >= 400:
        raise RuntimeError(f"CREDITS_READ_FAILED: Flow 返回 HTTP {status_code}。")

    credits = parse_nzlxg_credits(str(res.get("text") or ""))
    out: dict[str, Any] = {"ok": True, "credits": credits, "url": url, "mode": "pond-extension"}
    if res.get("account"):
        out["account"] = str(res["account"])
    return out


def check_status_via_pond(
    client: Any,
    classify_fn: Any,
    *,
    flow_url: str | None = None,
    include_credits: bool = True,
) -> dict[str, Any]:
    tabs_res = client.call_cmd("tabs_list", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
    existing_url = _find_session_tab_url(tabs_res)

    target_url = flow_url or FLOW_URL
    need_nav = not _flow_urls_match_home(existing_url, flow_url)

    nav: dict[str, Any] = {}
    if need_nav:
        nav = _navigate_flow_and_wait(client, target_url)

    probe = client.eval_expr(
        """(() => {
            let account = '';
            for (const e of document.querySelectorAll('button, a')) {
                const a = (e.getAttribute('aria-label') || '').trim();
                if (a.includes('@') || a.startsWith('Google Account:')) {
                    account = a.replace(/\\s+/g, ' ');
                    break;
                }
            }
            return {
                url: location.href,
                title: document.title,
                body: (document.body?.innerText || '').slice(0, 2600),
                account,
            };
        })()"""
    )
    probe = probe if isinstance(probe, dict) else {}
    url = str(probe.get("url") or nav.get("url") or existing_url)
    body = str(probe.get("body") or "")
    state = classify_fn(url, body)
    state["title"] = str(probe.get("title") or "")
    state["mode"] = "pond-extension"
    acct = str(probe.get("account") or "").strip()
    if acct:
        state["account"] = acct

    if include_credits and state.get("authenticated"):
        try:
            cr = fetch_credits_via_pond(client, flow_url=target_url, navigate_if_needed=False)
            state["credits"] = cr["credits"]
        except (RuntimeError, ValueError):
            pass
    return state


def inspect_via_pond(
    client: Any,
    target_url: str,
    screenshot_path: str | None,
    classify_fn: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    _navigate_flow_and_wait(client, target_url)

    inventory: dict[str, Any] = {}
    for attempt in range(4):
        inv = client.eval_expr(
            """(() => {
                const isVisible = (el) => {
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const sel = 'button, a, textarea, input, select, [role="button"], [role="tab"], [role="combobox"], [role="menuitem"], [role="option"], [contenteditable="true"]';
                const controls = [];
                for (const el of document.querySelectorAll(sel)) {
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
            })()"""
        )
        inventory = inv if isinstance(inv, dict) else {}
        if int(inventory.get("controlCount") or 0) > 2 or attempt == 3:
            break
        time.sleep(0.25)

    state = classify_fn(str(inventory.get("url") or ""), str(inventory.get("bodyTextSample") or ""))
    state["title"] = str(inventory.get("title") or "")
    inventory["mode"] = "pond-extension"
    inventory["authState"] = state

    if screenshot_path:
        try:
            shot = client.call_cmd(
                "screenshot",
                {"session": POND_SESSION_NAME, "full_page": False},
                timeout_ms=25_000,
            )
            b64 = str(shot.get("base64") or "")
            if b64:
                dst = Path(screenshot_path).expanduser()
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(base64.b64decode(b64))
                inventory["screenshot"] = str(dst)
        except RuntimeError as exc:
            inventory["screenshotError"] = str(exc)
    return inventory, state


def _strip_flow_project_subroute(url: str) -> str:
    """Strip /tools, /trash, or /edit/<id> subroutes back to the Flow project root URL."""
    text = (url or "").strip()
    m = re.match(r"^(https?://flow\.google\.com/(?:u/\d+/)?project/[^/?#]+)", text, flags=re.IGNORECASE)
    return m.group(1) if m else text


def _prepare_flow_project_via_pond(
    client: Any,
    *,
    desired_project: str | None,
    flow_url: str,
    save_project_url_fn: Any,
    state_file: Path,
) -> tuple[str, bool, str]:
    """Open or reuse the target Flow project, verify auth, close drawer/Agent, return (project_url, warm_hit, trigger_text)."""
    if desired_project:
        desired_project = _strip_flow_project_subroute(desired_project)
    tabs_res = client.call_cmd("tabs_list", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
    existing_url = _find_session_tab_url(tabs_res)

    warm_hit = False
    if desired_project:
        if _flow_urls_match_project(existing_url, desired_project) and not _is_flow_project_subroute(existing_url):
            warm_hit = True
        elif _flow_urls_match_project(existing_url, desired_project) and "/edit/" in existing_url:
            try:
                client.click(
                    'button[aria-label="Done editing"], button[aria-label="Back button to go to previous page"]',
                    timeout_ms=10_000,
                )
            except RuntimeError:
                pass
            for _ in range(10):
                now_url = str(client.eval_expr("location.href") or "")
                if _flow_urls_match_project(now_url, desired_project) and not _is_flow_project_subroute(now_url):
                    warm_hit = True
                    break
                time.sleep(0.1)

    if not warm_hit:
        nav_url = desired_project or flow_url
        _navigate_flow_and_wait(client, nav_url)

    probe = client.eval_expr(
        """(() => {
            const body = (document.body?.innerText || '').slice(0, 2600);
            const okBtn = Array.from(document.querySelectorAll('button'))
                .find(b => (b.innerText || '').trim() === 'OK, got it' && b.offsetParent !== null);
            if (okBtn) okBtn.click();
            const closeBtn = document.querySelector('button[aria-label="Close"]');
            const agentBtn = document.querySelector('button[aria-label="Flow Agent"]');
            const trigBtn = document.querySelector('button[aria-label="Settings trigger"]');
            return {
                url: location.href,
                body,
                hasClose: Boolean(closeBtn && closeBtn.offsetParent !== null),
                agentText: agentBtn ? (agentBtn.innerText || '').trim() : '',
                triggerText: trigBtn ? (trigBtn.innerText || '').trim() : '',
            };
        })()"""
    )
    probe = probe if isinstance(probe, dict) else {}
    cur_url = str(probe.get("url") or "")
    body = str(probe.get("body") or "")
    lower_url = cur_url.lower()
    if (
        "accounts.google.com" in lower_url
        or "/about" in lower_url
        or (("Create with Flow" in body or "使用 Google Flow 创建" in body) and len(body) < 2500)
    ):
        raise RuntimeError(f"AUTH_REQUIRED: 日常 Chrome 中未登录 Google Flow ({cur_url})。")

    project_url = cur_url
    trigger_text = str(probe.get("triggerText") or "")
    if "/project/" not in lower_url:
        editor_ready_sel = (
            'button[aria-label="Settings trigger"], button[aria-label="Flow Agent"], button[aria-label="Close"]'
        )
        client.click('button:has-text("New project")', timeout_ms=15_000)
        try:
            client.wait_for(editor_ready_sel, timeout_ms=15_000)
        except RuntimeError:
            maybe_url = str(client.eval_expr("location.href") or "")
            if "/project/" not in maybe_url.lower():
                try:
                    client.click('button:has-text("New project")', timeout_ms=10_000)
                except RuntimeError:
                    pass
            client.wait_for(editor_ready_sel, timeout_ms=25_000)
        info2 = client.eval_expr(
            "(() => { const c = document.querySelector('button[aria-label=\"Close\"]'); "
            "const a = document.querySelector('button[aria-label=\"Flow Agent\"]'); "
            "const t = document.querySelector('button[aria-label=\"Settings trigger\"]'); "
            "return { url: location.href, hasClose: Boolean(c && c.offsetParent !== null), "
            "agentText: a ? (a.innerText || '').trim() : '', triggerText: t ? (t.innerText || '').trim() : '' }; })()"
        )
        info2 = info2 if isinstance(info2, dict) else {}
        project_url = str(info2.get("url") or "")
        probe["hasClose"] = info2.get("hasClose", False)
        probe["agentText"] = info2.get("agentText", "")
        trigger_text = str(info2.get("triggerText") or "")

    save_project_url_fn(state_file, project_url)

    if probe.get("hasClose"):
        try:
            client.click('button[aria-label="Close"]', timeout_ms=5_000)
            time.sleep(0.12)
        except RuntimeError:
            pass

    if not trigger_text:
        client.wait_for('button[aria-label="Settings trigger"], button[aria-label="Flow Agent"]', timeout_ms=15_000)
        post = client.eval_expr(
            "(() => { const a = document.querySelector('button[aria-label=\"Flow Agent\"]'); "
            "const t = document.querySelector('button[aria-label=\"Settings trigger\"]'); "
            "return { agentText: a ? (a.innerText || '').trim() : '', triggerText: t ? (t.innerText || '').trim() : '' }; })()"
        )
        if isinstance(post, dict):
            probe["agentText"] = post.get("agentText", "")
            trigger_text = str(post.get("triggerText") or "")

    if str(probe.get("agentText") or "") == "spark":
        client.click('button[aria-label="Flow Agent"]', timeout_ms=10_000)

    _close_overlay_if_open(client)
    if not trigger_text:
        client.wait_for('button[aria-label="Settings trigger"]', timeout_ms=10_000)
        trigger_text = str(
            client.eval_expr("(document.querySelector('button[aria-label=\"Settings trigger\"]')?.innerText || '').trim()")
            or ""
        )

    return project_url, warm_hit, trigger_text


# ---------------------------------------------------------------------------
# Composer Settings, Duration Slider, Credit Quote, Monitor, Submit & Download
# ---------------------------------------------------------------------------


def _read_overlay_settings_state(client: Any) -> dict[str, Any]:
    res = client.eval_expr(
        """(() => {
            const ov = document.querySelector('.cdk-overlay-container');
            if (!ov) return { open: false };
            const checkedRadios = Array.from(ov.querySelectorAll('button[role="radio"][aria-checked="true"]'))
                .map(b => (b.innerText || '').trim().replace(/\\s+/g, ' '));
            const allRadios = Array.from(ov.querySelectorAll('button[role="radio"]'))
                .map(b => ({ text: (b.innerText || '').trim().replace(/\\s+/g, ' '), checked: b.getAttribute('aria-checked') === 'true' }));
            const ddAspect = Array.from(ov.querySelectorAll('button')).find(
                b => (b.getAttribute('aria-label') || '').startsWith('Aspect ratio:')
                    || (/arrow_drop_down/.test(b.innerText || '') && /\\d+:\\d+|original|square|landscape|portrait/i.test(b.innerText || ''))
            );
            const modelBtn = ov.querySelector('button[aria-label="Select model family"]')
                || document.querySelector('button[aria-label="Select model family"]');
            const slider = ov.querySelector('input[aria-label="Length"]');
            return {
                open: true,
                panelText: (ov.innerText || '').trim(),
                checkedRadios,
                allRadios,
                aspectDropdown: ddAspect ? (ddAspect.innerText || '').trim().replace(/\\s+/g, ' ') : null,
                modelText: modelBtn ? (modelBtn.innerText || '').trim().replace(/\\s+/g, ' ') : '',
                hasLengthSlider: Boolean(slider),
                sliderVal: slider ? Number(slider.value) : null,
                sliderMin: slider ? Number(slider.min || 0) : null,
                sliderMax: slider ? Number(slider.max || 12) : null,
            };
        })()"""
    )
    return res if isinstance(res, dict) else {"open": False}


def _dom_click_overlay_radio(
    client: Any,
    target_text: str,
    *,
    exact: bool = False,
) -> dict[str, Any]:
    """Click a matching radio button inside .cdk-overlay-container via fast DOM eval (~8ms vs ~3s Pond click)."""
    want = target_text.strip().lower()
    res = client.eval_expr(
        f"""(() => {{
            const ov = document.querySelector('.cdk-overlay-container');
            if (!ov) return {{ found: false, clicked: false, alreadyChecked: false }};
            const want = {json.dumps(want)};
            const exact = {"true" if exact else "false"};
            const radios = Array.from(ov.querySelectorAll('button[role="radio"]'));
            const norm = el => (el.innerText || '').trim().replace(/\\s+/g, ' ').toLowerCase();
            let hit = radios.find(el => norm(el) === want);
            if (!hit && !exact) {{
                hit = radios.find(el => {{
                    const t = norm(el);
                    return t === want || t.endsWith(' ' + want) || t.startsWith(want + ' ') || t.includes(want);
                }});
            }}
            if (!hit) return {{ found: false, clicked: false, alreadyChecked: false }};
            const disabled = Boolean(hit.disabled || hit.getAttribute('aria-disabled') === 'true');
            const checked = hit.getAttribute('aria-checked') === 'true';
            if (disabled) return {{ found: true, clicked: false, disabled: true, alreadyChecked: checked }};
            if (!checked) hit.click();
            return {{ found: true, clicked: !checked, disabled: false, alreadyChecked: checked }};
        }})()"""
    )
    return res if isinstance(res, dict) else {"found": False, "clicked": False, "alreadyChecked": False}


def _select_model_in_overlay(client: Any, model_label: str, current_model: str) -> str:
    """Switch the Flow model family via exact normalized matching and fail fast with live options if absent."""
    want_norm = _normalize_model_name(model_label).lower()
    cur_clean = _normalize_model_name(current_model)
    if cur_clean and cur_clean.lower() == want_norm:
        return cur_clean

    opened = bool(
        client.eval_expr(
            """(() => {
                const btn = document.querySelector('.cdk-overlay-container button[aria-label="Select model family"]')
                    || document.querySelector('button[aria-label="Select model family"]');
                if (!btn || btn.disabled) return false;
                btn.click();
                return true;
            })()"""
        )
    )
    if not opened:
        client.click('button[aria-label="Select model family"]', timeout_ms=10_000)

    options: list[dict[str, Any]] = []
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        raw_opts = client.eval_expr(
            """(() => {
                const items = Array.from(document.querySelectorAll(
                    '.cdk-overlay-container [role="menuitem"], '
                    + '.cdk-overlay-container [role="option"], '
                    + '.cdk-overlay-container mat-option'
                )).filter(el => ((el.innerText || '').trim().length > 0));
                return items.map((el, idx) => ({
                    index: idx,
                    text: (el.innerText || '').trim().replace(/\\s+/g, ' '),
                    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                }));
            })()"""
        )
        if isinstance(raw_opts, list) and raw_opts:
            options = [x for x in raw_opts if isinstance(x, dict)]
            break
        time.sleep(0.06)

    if not options:
        _close_overlay_if_open(client)
        raise RuntimeError(f"MODEL_MENU_EMPTY: 点击模型下拉框后未读取到模型选项（目标: '{model_label}'）。")

    normalized_opts = [
        {
            "index": int(opt.get("index", i)),
            "raw": str(opt.get("text") or ""),
            "clean": _normalize_model_name(str(opt.get("text") or "")),
            "disabled": bool(opt.get("disabled")),
        }
        for i, opt in enumerate(options)
    ]

    chosen: dict[str, Any] | None = None
    for opt in normalized_opts:
        if opt["clean"].lower() == want_norm:
            chosen = opt
            break
    if chosen is None:
        # Word-bounded partial match (avoid 'Nano Banana 2' matching 'Nano Banana 2.1')
        pat = re.compile(rf"(?:^|\b){re.escape(want_norm)}(?:$|\b)", re.IGNORECASE)
        for opt in normalized_opts:
            if pat.search(opt["clean"]) or pat.search(opt["raw"]):
                chosen = opt
                break
    if chosen is None:
        for opt in normalized_opts:
            if want_norm in opt["clean"].lower() or want_norm in opt["raw"].lower():
                chosen = opt
                break

    if chosen is None:
        avail = [o["clean"] or o["raw"] for o in normalized_opts]
        try:
            client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
        except RuntimeError:
            pass
        raise RuntimeError(f"MODEL_NOT_FOUND: 模型 '{model_label}' 不在当前 Flow 菜单中，可用模型: {avail}")

    if chosen["disabled"]:
        avail = [o["clean"] or o["raw"] for o in normalized_opts if not o["disabled"]]
        try:
            client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
        except RuntimeError:
            pass
        raise RuntimeError(f"MODEL_DISABLED: 模型 '{chosen['clean']}' 当前不可选，可用模型: {avail}")

    clicked = bool(
        client.eval_expr(
            f"""(() => {{
                const wantRaw = {json.dumps(chosen['raw'])};
                const items = Array.from(document.querySelectorAll(
                    '.cdk-overlay-container [role="menuitem"], '
                    + '.cdk-overlay-container [role="option"], '
                    + '.cdk-overlay-container mat-option'
                )).filter(el => ((el.innerText || '').trim().length > 0));
                const hit = items.find(el => (el.innerText || '').trim().replace(/\\s+/g, ' ') === wantRaw)
                    || items[{chosen['index']}];
                if (!hit) return false;
                hit.click();
                return true;
            }})()"""
        )
    )
    if not clicked:
        raise RuntimeError(f"无法点击模型选项 '{chosen['clean']}'。")
    time.sleep(0.14)
    return chosen["clean"] or model_label


def _select_aspect_in_overlay(client: Any, aspect: str, st: dict[str, Any]) -> None:
    """Select image/video aspect ratio via radio button OR Angular CDK menuitemradio dropdown."""
    checked = set(st.get("checkedRadios") or [])
    all_radios = st.get("allRadios") or []
    ratio_re = re.compile(rf"(?:^|\s){re.escape(aspect)}(?:\s|$)")

    has_aspect_radio = any(ratio_re.search(str(r.get("text") or "")) for r in all_radios)
    if has_aspect_radio:
        if not any(ratio_re.search(str(x)) for x in checked):
            res = _dom_click_overlay_radio(client, aspect, exact=False)
            if not res.get("found"):
                client.click(f'button[role="radio"]:has-text("{aspect}")', timeout_ms=10_000)
            time.sleep(0.08)
        return

    dd_aspect = st.get("aspectDropdown")
    if dd_aspect is not None:
        if ratio_re.search(str(dd_aspect)):
            return
        opened = bool(
            client.eval_expr(
                """(() => {
                    const ov = document.querySelector('.cdk-overlay-container');
                    const dd = ov && Array.from(ov.querySelectorAll('button')).find(
                        b => (b.getAttribute('aria-label') || '').startsWith('Aspect ratio:')
                            || (/arrow_drop_down/.test(b.innerText || '') && /\\d+:\\d+|original|square|landscape|portrait/i.test(b.innerText || ''))
                    );
                    if (!dd || dd.disabled) return false;
                    dd.click();
                    return true;
                })()"""
            )
        )
        if not opened:
            raise RuntimeError(f"ASPECT_NOT_FOUND: 未找到长宽比下拉触发器（目标: {aspect}）。")

        opts: list[dict[str, Any]] = []
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            raw_opts = client.eval_expr(
                """(() => {
                    const items = Array.from(document.querySelectorAll(
                        '.cdk-overlay-container [role="menuitemradio"], '
                        + '.cdk-overlay-container [role="menuitem"], '
                        + '.cdk-overlay-container [role="option"]'
                    )).filter(el => /\\b\\d+:\\d+\\b/.test((el.innerText || '').trim()));
                    return items.map((el, idx) => ({
                        index: idx,
                        text: (el.innerText || '').trim().replace(/\\s+/g, ' '),
                        disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                    }));
                })()"""
            )
            if isinstance(raw_opts, list) and raw_opts:
                opts = [x for x in raw_opts if isinstance(x, dict)]
                break
            time.sleep(0.06)

        prefix_re = re.compile(rf"^{re.escape(aspect)}(?:\s|$)")
        hit_opt = next((o for o in opts if prefix_re.search(str(o.get("text") or ""))), None)
        if hit_opt is None:
            avail = [str(o.get("text") or "") for o in opts]
            try:
                client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
            except RuntimeError:
                pass
            raise RuntimeError(f"ASPECT_NOT_FOUND: 长宽比 '{aspect}' 不在当前 Flow 菜单中，可用项: {avail}")

        clicked = bool(
            client.eval_expr(
                f"""(() => {{
                    const wantText = {json.dumps(str(hit_opt.get('text') or ''))};
                    const items = Array.from(document.querySelectorAll(
                        '.cdk-overlay-container [role="menuitemradio"], '
                        + '.cdk-overlay-container [role="menuitem"], '
                        + '.cdk-overlay-container [role="option"]'
                    )).filter(el => /\\b\\d+:\\d+\\b/.test((el.innerText || '').trim()));
                    const hit = items.find(el => (el.innerText || '').trim().replace(/\\s+/g, ' ') === wantText)
                        || items[{int(hit_opt['index'])}];
                    if (!hit) return false;
                    hit.click();
                    return true;
                }})()"""
            )
        )
        if not clicked:
            raise RuntimeError(f"无法点击长宽比选项 '{aspect}'。")
        time.sleep(0.1)
        return

    res = _dom_click_overlay_radio(client, aspect, exact=False)
    if not res.get("found"):
        client.wait_for(f'button[role="radio"]:has-text("{aspect}")', timeout_ms=8_000)
        client.click(f'button[role="radio"]:has-text("{aspect}")', timeout_ms=8_000)


def _set_video_duration_in_overlay(client: Any, duration_s: int) -> int:
    """Adjust Flow's Length mat-slider (Omni 1.2 Flash, 3-15 Sec) until overlay shows `<duration_s> Sec`."""
    st = _read_overlay_settings_state(client)
    if not st.get("hasLengthSlider"):
        raise RuntimeError(
            f"DURATION_UNSUPPORTED: 当前视频模型 ({_normalize_model_name(str(st.get('modelText') or '')) or 'default'}) 不支持自定义时长 --duration {duration_s}s。"
        )
    min_v = int(st.get("sliderMin") if st.get("sliderMin") is not None else 0)
    max_v = int(st.get("sliderMax") if st.get("sliderMax") is not None else 12)
    cur_v = int(st.get("sliderVal") if st.get("sliderVal") is not None else 5)
    m = _DURATION_SEC_RE.search(str(st.get("panelText") or ""))
    cur_sec = int(m.group(1)) if m else None
    if cur_sec == duration_s:
        return duration_s

    target_v = (cur_v + (duration_s - cur_sec)) if cur_sec is not None else (duration_s - 3)
    if target_v < min_v or target_v > max_v:
        min_sec = cur_sec - (cur_v - min_v) if cur_sec is not None else (min_v + 3)
        max_sec = cur_sec + (max_v - cur_v) if cur_sec is not None else (max_v + 3)
        raise RuntimeError(
            f"DURATION_OUT_OF_RANGE: --duration {duration_s} 超出当前模型支持范围 ({min_sec}-{max_sec} 秒)。"
        )

    for _ in range(3):
        client.eval_expr(
            f"""(() => {{
                const ov = document.querySelector('.cdk-overlay-container');
                const inp = ov && ov.querySelector('input[aria-label="Length"]');
                if (!inp) return false;
                const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                if (setter) setter.call(inp, '{target_v}');
                else inp.value = '{target_v}';
                inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return true;
            }})()"""
        )
        # Wait for Angular mat-slider change detection before reading label (never trust same-tick DOM)
        got_sec: int | None = None
        settle_deadline = time.monotonic() + 0.5
        while time.monotonic() < settle_deadline:
            time.sleep(0.14)
            st2 = _read_overlay_settings_state(client)
            m2 = _DURATION_SEC_RE.search(str(st2.get("panelText") or ""))
            if m2 and st2.get("sliderVal") == target_v:
                got_sec = int(m2.group(1))
                break
            if m2:
                got_sec = int(m2.group(1))
        if got_sec == duration_s:
            return duration_s
        if got_sec is not None:
            delta = duration_s - got_sec
            next_v = max(min_v, min(max_v, target_v + delta))
            if next_v == target_v:
                break
            target_v = next_v
    raise RuntimeError(f"设置视频时长 --duration {duration_s}s 失败，页面未更新为 {duration_s} Sec。")


def _await_stable_credit_quote(client: Any, *, timeout_s: float = 0.8) -> tuple[int | None, str]:
    time.sleep(0.12)
    deadline = time.monotonic() + timeout_s
    prev_q: int | None = None
    last_text = ""
    while True:
        txt = str(client.eval_expr("(document.querySelector('.cdk-overlay-container')?.innerText || '').trim()") or "")
        last_text = txt
        q = parse_credit_quote(txt)
        if q is not None and q == prev_q:
            return q, last_text
        if time.monotonic() >= deadline:
            return q, last_text
        prev_q = q
        time.sleep(0.07)


def _configure_image_settings_via_pond(
    client: Any,
    *,
    trigger_text: str,
    aspect: str,
    aspect_icon: str,
    count: int,
    model_label: str | None,
    thinking_label: str | None,
    quality: str = "2k",
    max_credits: int | None = None,
) -> dict[str, Any]:
    """Configure Flow Image settings in strict Model-First order with native 1k/2k and fast DOM clicks."""
    count_marker = f"x{count}"
    lower_trigger = trigger_text.lower()
    is_image_model = ("nano banana" in lower_trigger) or ("imagen" in lower_trigger)
    want_norm = _normalize_model_name(model_label or "").lower()
    trigger_first_line = _normalize_model_name(trigger_text.splitlines()[0] if trigger_text else "").lower()
    model_matched = True if not want_norm else (want_norm in lower_trigger and (not trigger_first_line or want_norm in trigger_first_line))
    # Nano Banana 3 exposes 1k/2k native resolution radios NOT shown in the collapsed trigger text,
    # so always inspect the fast overlay (~120ms) for Nano Banana 3 or non-icon aspect ratios.
    has_hidden_native_res = ("nano banana 3" in want_norm) or ("nano banana 3" in lower_trigger)
    can_fast_skip = (
        is_image_model
        and bool(aspect_icon)
        and (aspect_icon in trigger_text)
        and (count_marker in trigger_text)
        and model_matched
        and (thinking_label is None)
        and (max_credits is None)
        and (not has_hidden_native_res)
    )
    if can_fast_skip:
        return {
            "quotedCredits": None,
            "resolvedModel": _normalize_model_name(model_label or trigger_first_line) or None,
            "nativeGenerationResolution": None,
        }

    run_batch_via_pond(
        client,
        [
            {"action": "click", "target": 'button[aria-label="Settings trigger"]', "timeout_ms": 10_000},
            {"action": "wait", "target": 'button[role="radio"]:has-text("Image")', "timeout_ms": 10_000},
        ],
        timeout_ms=25_000,
    )

    try:
        st = _read_overlay_settings_state(client)
        checked = set(st.get("checkedRadios") or [])
        if not any("Image" in x for x in checked):
            res = _dom_click_overlay_radio(client, "Image", exact=False)
            if not res.get("found"):
                client.click('button[role="radio"]:has-text("Image")', timeout_ms=10_000)
            time.sleep(0.12)
            st = _read_overlay_settings_state(client)

        # 1. Switch model FIRST because available radios (1k/2k, Thinking level) depend on the active model.
        resolved_model = _normalize_model_name(str(st.get("modelText") or ""))
        if model_label:
            resolved_model = _select_model_in_overlay(client, model_label, str(st.get("modelText") or ""))
            st = _read_overlay_settings_state(client)

        all_radios = st.get("allRadios") or []
        radio_texts_low = {str(r.get("text") or "").strip().lower() for r in all_radios}
        checked_low = {str(x).strip().lower() for x in (st.get("checkedRadios") or [])}

        # 2. Native generation resolution radios (Nano Banana 3 exposes '1k' / '2k' directly in Settings)
        native_gen_res: str | None = None
        if {"1k", "2k"} & radio_texts_low:
            want_gen_res = "1k" if quality.lower() == "1k" else "2k"
            if want_gen_res in radio_texts_low:
                if want_gen_res not in checked_low:
                    _dom_click_overlay_radio(client, want_gen_res, exact=True)
                    time.sleep(0.08)
                native_gen_res = want_gen_res

        # 3. Aspect ratio (supports all 14 menuitemradio dropdown ratios + legacy radios)
        _select_aspect_in_overlay(client, aspect, st)

        # 4. Thinking level (validate model support before clicking)
        if thinking_label:
            want_th = thinking_label.strip().lower()
            has_thinking = bool({"low", "medium", "high"} & radio_texts_low)
            if not has_thinking:
                raise RuntimeError(
                    f"THINKING_UNSUPPORTED: 当前图像模型 ({resolved_model or 'default'}) 不支持 --thinking {thinking_label}。"
                )
            if want_th not in checked_low:
                res = _dom_click_overlay_radio(client, thinking_label, exact=True)
                if not res.get("found"):
                    raise RuntimeError(
                        f"THINKING_UNSUPPORTED: 当前图像模型 ({resolved_model or 'default'}) 面板中未找到思考档位 '{thinking_label}'。"
                    )
                time.sleep(0.08)

        # 5. Output count (x1..x4)
        want_cnt = f"x{count}"
        if want_cnt not in checked_low:
            res = _dom_click_overlay_radio(client, want_cnt, exact=True)
            if not res.get("found"):
                client.click(f'button[role="radio"]:has-text("{want_cnt}")', timeout_ms=10_000)
            time.sleep(0.08)

        quoted, _ = _await_stable_credit_quote(client)
        enforce_credit_cap(quoted, max_credits, route="image")
        return {
            "quotedCredits": quoted,
            "resolvedModel": resolved_model or model_label,
            "nativeGenerationResolution": native_gen_res,
        }
    finally:
        try:
            client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
            time.sleep(0.08)
        except RuntimeError:
            pass


def _configure_video_settings_via_pond(
    client: Any,
    *,
    use_frames_mode: bool,
    aspect: str,
    resolution: str,
    resolution_explicit: bool = False,
    count: int,
    model_label: str | None,
    duration_s: int | None,
    max_credits: int | None,
) -> dict[str, Any]:
    """Configure Flow Video settings in Model-First order with Veo 3.1/Omni 1.1 capability handling."""
    run_batch_via_pond(
        client,
        [
            {"action": "click", "target": 'button[aria-label="Settings trigger"]', "timeout_ms": 10_000},
            {"action": "wait", "target": 'button[role="radio"]:has-text("Video")', "timeout_ms": 10_000},
        ],
        timeout_ms=25_000,
    )

    applied_duration: int | None = None
    resolved_model: str | None = None
    resolved_resolution: str | None = resolution
    quoted: int | None = None

    try:
        st = _read_overlay_settings_state(client)
        checked = set(st.get("checkedRadios") or [])
        if not any("Video" in x for x in checked):
            res = _dom_click_overlay_radio(client, "Video", exact=False)
            if not res.get("found"):
                client.click('button[role="radio"]:has-text("Video")', timeout_ms=10_000)
            time.sleep(0.12)
            st = _read_overlay_settings_state(client)

        # 1. Select video model FIRST so resolution/duration controls reflect the real model
        resolved_model = _normalize_model_name(str(st.get("modelText") or ""))
        if model_label:
            resolved_model = _select_model_in_overlay(client, model_label, str(st.get("modelText") or ""))
            st = _read_overlay_settings_state(client)

        checked = set(st.get("checkedRadios") or [])
        all_radios = st.get("allRadios") or []

        # 2. Frames vs Ingredients mode
        mode_radio = "Frames" if use_frames_mode else "Ingredients"
        if not any(mode_radio in x for x in checked):
            res = _dom_click_overlay_radio(client, mode_radio, exact=False)
            if not res.get("found"):
                if use_frames_mode:
                    raise RuntimeError("当前 Flow 视频设置面板未找到 'Frames' 模式按钮，无法挂载 --start-frame/--end-frame。")
            else:
                time.sleep(0.1)
                st = _read_overlay_settings_state(client)
                checked = set(st.get("checkedRadios") or [])
                all_radios = st.get("allRadios") or []

        # 3. Aspect ratio (16:9 / 9:16)
        _select_aspect_in_overlay(client, aspect, st)

        # 4. Resolution (360p / 720p) — only toggle when the active model exposes resolution radios
        res_radios = [
            str(r.get("text") or "")
            for r in all_radios
            if re.search(r"\b(360p|720p|1080p)\b", str(r.get("text") or ""), re.IGNORECASE)
        ]
        if res_radios:
            if not any(resolution.lower() in x.lower() for x in checked):
                res = _dom_click_overlay_radio(client, resolution, exact=False)
                if not res.get("found"):
                    raise RuntimeError(
                        f"RESOLUTION_UNSUPPORTED: 当前视频模型 ({resolved_model or 'default'}) 不支持 --resolution {resolution}（可用: {res_radios}）。"
                    )
                time.sleep(0.08)
            resolved_resolution = resolution
        else:
            if resolution_explicit:
                raise RuntimeError(
                    f"RESOLUTION_UNSUPPORTED: 当前视频模型 ({resolved_model or 'default'}) 不提供生成分辨率切换选项（收到显式 --resolution {resolution}）。"
                )
            resolved_resolution = "model-default"

        # 5. Output count (x1..x4)
        want_cnt = f"x{count}"
        if not any(want_cnt == x.strip().lower() for x in checked):
            res = _dom_click_overlay_radio(client, want_cnt, exact=True)
            if not res.get("found"):
                client.click(f'button[role="radio"]:has-text("{want_cnt}")', timeout_ms=10_000)
            time.sleep(0.08)

        # 6. Duration slider (Omni 1.2 Flash, 3-15 Sec)
        if duration_s is not None:
            applied_duration = _set_video_duration_in_overlay(client, duration_s)

        quoted, panel_txt = _await_stable_credit_quote(client)
        if applied_duration is None:
            m_dur = _DURATION_SEC_RE.search(panel_txt)
            if m_dur:
                applied_duration = int(m_dur.group(1))
        enforce_credit_cap(quoted, max_credits, route="video")
    finally:
        try:
            client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
            time.sleep(0.08)
        except RuntimeError:
            pass

    if duration_s is not None:
        trig_now = str(
            client.eval_expr("(document.querySelector('button[aria-label=\"Settings trigger\"]')?.innerText || '').trim()")
            or ""
        )
        m_trig = re.search(r"\b(\d+)s\b", trig_now, re.IGNORECASE)
        if m_trig and int(m_trig.group(1)) != duration_s:
            raise RuntimeError(
                f"DURATION_VERIFY_FAILED: 目标时长 {duration_s}s 未生效（触发器显示 '{trig_now.replace(chr(10), ' ')}'），已拦截提交。"
            )
    return {
        "quotedCredits": quoted,
        "durationSeconds": applied_duration,
        "resolvedModel": resolved_model or model_label,
        "resolvedResolution": resolved_resolution,
    }


def _install_generation_monitor_via_pond(client: Any) -> None:
    """Observe Flow fetch/XHR generation errors (WAF unusual activity / 429 / quota) non-intrusively."""
    try:
        client.eval_expr(
            r"""(() => {
                window.__flowGenNetEvents = [];
                const pushEvt = (status, url, body) => {
                    const u = String(url || '');
                    const b = String(body || '');
                    const up = b.toUpperCase();
                    if (
                        status >= 400
                        || up.includes('PUBLIC_ERROR_UNUSUAL_ACTIVITY')
                        || up.includes('UNUSUAL_ACTIVITY')
                        || up.includes('RESOURCE_EXHAUSTED')
                        || up.includes('RATE_LIMIT')
                        || up.includes('INSUFFICIENT_CREDITS')
                        || up.includes('NOT_ENOUGH_CREDITS')
                        || up.includes('QUOTA_EXCEEDED')
                    ) {
                        window.__flowGenNetEvents.push({
                            status: Number(status || 0),
                            url: u.slice(0, 180),
                            body: b.slice(0, 400),
                            ts: Date.now(),
                        });
                    }
                };
                if (!window.__flowOrigGenFetch) {
                    window.__flowOrigGenFetch = window.fetch;
                    window.fetch = async function(input, init) {
                        const resp = await window.__flowOrigGenFetch.call(this, input, init);
                        try {
                            const url = typeof input === 'string' ? input : (input && input.url) || '';
                            if (/batchexecute|aisandbox|\/upload\/|\/v1\//i.test(url) && !/\/asb\//i.test(url)) {
                                const ct = (resp.headers && resp.headers.get('content-type')) || '';
                                if (resp.status >= 400 || /json|text|javascript/i.test(ct)) {
                                    resp.clone().text().then(txt => pushEvt(resp.status, url, txt)).catch(() => {});
                                }
                            }
                        } catch {}
                        return resp;
                    };
                }
                if (!window.__flowOrigGenXhrOpen) {
                    window.__flowOrigGenXhrOpen = XMLHttpRequest.prototype.open;
                    XMLHttpRequest.prototype.open = function(m, u, ...rest) {
                        this.__pondGenUrl = String(u || '');
                        this.addEventListener('loadend', () => {
                            try {
                                const url = this.__pondGenUrl || '';
                                if (/batchexecute|aisandbox|\/upload\/|\/v1\//i.test(url) && !/\/asb\//i.test(url)) {
                                    const body = typeof this.responseText === 'string' ? this.responseText : '';
                                    if (this.status >= 400 || /UNUSUAL_ACTIVITY|RESOURCE_EXHAUSTED|RATE_LIMIT|CREDITS|QUOTA/i.test(body)) {
                                        pushEvt(this.status, url, body);
                                    }
                                }
                            } catch {}
                        });
                        return window.__flowOrigGenXhrOpen.call(this, m, u, ...rest);
                    };
                }
                return true;
            })()""",
            main_world=True,
        )
    except RuntimeError:
        pass


def _cleanup_generation_monitor_via_pond(client: Any) -> None:
    try:
        client.eval_expr(
            r"""(() => {
                if (window.__flowOrigGenFetch) {
                    window.fetch = window.__flowOrigGenFetch;
                    delete window.__flowOrigGenFetch;
                }
                if (window.__flowOrigGenXhrOpen) {
                    XMLHttpRequest.prototype.open = window.__flowOrigGenXhrOpen;
                    delete window.__flowOrigGenXhrOpen;
                }
                delete window.__flowGenNetEvents;
            })()""",
            main_world=True,
        )
    except RuntimeError:
        pass


def _read_generation_net_events(client: Any) -> list[dict[str, Any]]:
    try:
        raw = client.eval_expr("window.__flowGenNetEvents || []", main_world=True)
        return [x for x in (raw if isinstance(raw, list) else []) if isinstance(x, dict)]
    except RuntimeError:
        return []


def _submit_flow_prompt_via_pond(client: Any, *, expected_prompt_nonempty: bool = True) -> str:
    """Submit Flow ProseMirror prompt reliably even inside a collapsed background Pond tab."""
    for _ in range(20):
        disabled = bool(
            client.eval_expr("Boolean(document.querySelector('button[aria-label=\"Start generation\"]')?.disabled)")
        )
        if not disabled:
            break
        time.sleep(0.08)

    if bool(client.eval_expr("Boolean(document.querySelector('button[aria-label=\"Start generation\"]')?.disabled)")):
        raise RuntimeError("SUBMIT_DISABLED: 'Start generation' 按钮仍为禁用状态，请检查提示词、参考图或 Flow 额度。")

    def _is_submitted() -> bool:
        st = client.eval_expr(
            "({ tbLen: (document.querySelector('div[role=\"textbox\"][aria-label=\"What do you want to create?\"]')?.innerText || '').trim().length, "
            "chips: document.querySelectorAll('button[aria-label=\"Ingredient\"]').length, "
            "startDis: Boolean(document.querySelector('button[aria-label=\"Start generation\"]')?.disabled) })"
        )
        if not isinstance(st, dict):
            return False
        if expected_prompt_nonempty and int(st.get("tbLen") or 0) == 0:
            return True
        if bool(st.get("startDis")) and int(st.get("chips") or 0) == 0:
            return True
        return False

    tb_sel = 'div[role="textbox"][aria-label="What do you want to create?"]'
    client.click(tb_sel, timeout_ms=10_000)
    time.sleep(0.08)
    client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Enter"}, timeout_ms=10_000)
    deadline = time.monotonic() + 2.8
    while time.monotonic() < deadline:
        if _is_submitted():
            return "enter"
        net_fail = classify_network_failure(_read_generation_net_events(client))
        if net_fail:
            raise RuntimeError(net_fail[1])
        time.sleep(0.12)

    client.click('button[aria-label="Start generation"]', timeout_ms=10_000)
    deadline2 = time.monotonic() + 2.8
    while time.monotonic() < deadline2:
        if _is_submitted():
            return "button"
        net_fail = classify_network_failure(_read_generation_net_events(client))
        if net_fail:
            raise RuntimeError(net_fail[1])
        time.sleep(0.12)

    alerts = client.eval_expr(
        "Array.from(document.querySelectorAll('[role=\"alert\"], .mat-mdc-snack-bar-label, simple-snack-bar'))"
        ".map(e => (e.innerText || '').trim()).filter(Boolean).slice(0, 3)"
    )
    alert_msg = f" 页面提示: {'; '.join(alerts)}" if isinstance(alerts, list) and alerts else ""
    raise RuntimeError(f"SUBMIT_NOT_ACCEPTED: 已尝试 Enter 与点击 Start generation，但 Flow 输入框未提交清空。{alert_msg}")


def _scroll_flow_grid_to_top(client: Any) -> None:
    try:
        client.eval_expr(
            """(() => {
                window.scrollTo(0, 0);
                const firstTile = document.querySelector('flow-tile-container');
                let p = firstTile ? firstTile.parentElement : null;
                while (p) {
                    if (p.scrollTop && p.scrollTop > 0) p.scrollTop = 0;
                    p = p.parentElement;
                }
            })()"""
        )
    except RuntimeError:
        pass


def _await_overlay_download_click(client: Any, *, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        clicked = bool(
            client.eval_expr(
                """(() => {
                    const hit = Array.from(document.querySelectorAll('.cdk-overlay-container [role="menuitem"]'))
                        .find(e => /\\bDownload\\b/i.test(e.innerText || '') && !e.disabled);
                    if (!hit) return false;
                    hit.click();
                    return true;
                })()"""
            )
        )
        if clicked:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.06)


def _pick_quality_menu_item_detailed(
    client: Any,
    tokens: list[str],
    *,
    allow_original_fallback: bool,
    timeout_s: float = 2.5,
) -> dict[str, Any]:
    """Pick a Download submenu quality item, failing fast if the requested option is disabled or absent."""
    deadline = time.monotonic() + timeout_s
    tokens_json = json.dumps([t.lower() for t in tokens])
    orig_flag = "true" if allow_original_fallback else "false"
    last_quality_items: list[dict[str, Any]] = []
    menu_ready_since: float | None = None

    while True:
        res = client.eval_expr(
            f"""(() => {{
                const tokens = {tokens_json};
                const allowOrig = {orig_flag};
                const allItems = Array.from(document.querySelectorAll('.cdk-overlay-container [role="menuitem"]'));
                const qItems = allItems.filter(e =>
                    /\\b(270p|360p|480p|720p|1080p|1k|2k|4k|8k|original size|upscaled|gif)\\b/i.test(e.innerText || '')
                );
                const summary = qItems.map(e => ({{
                    text: (e.innerText || '').trim().replace(/\\s+/g, ' '),
                    disabled: Boolean(e.disabled || e.getAttribute('aria-disabled') === 'true'),
                }}));
                const isDisabled = e => Boolean(e.disabled || e.getAttribute('aria-disabled') === 'true');
                const pool = qItems.length > 0 ? qItems : allItems;

                let disabledMatch = null;
                let hit = null;
                for (const tok of tokens) {{
                    const matches = pool.filter(e => (e.innerText || '').toLowerCase().includes(tok));
                    hit = matches.find(e => !isDisabled(e)) || null;
                    if (hit) break;
                    if (!disabledMatch && matches.length > 0) {{
                        disabledMatch = (matches[0].innerText || '').trim().replace(/\\s+/g, ' ');
                    }}
                }}
                if (!hit && allowOrig && !disabledMatch) {{
                    hit = pool.find(e => /original size/i.test(e.innerText || '') && !isDisabled(e)) || null;
                }}
                if (hit) {{
                    hit.click();
                    return {{
                        picked: (hit.innerText || '').trim().replace(/\\s+/g, ' '),
                        disabledMatch: null,
                        qualityItems: summary,
                    }};
                }}
                return {{ picked: null, disabledMatch, qualityItems: summary }};
            }})()"""
        )
        if isinstance(res, dict):
            if res.get("picked"):
                return res
            q_items = res.get("qualityItems") or []
            if q_items:
                last_quality_items = q_items
                if res.get("disabledMatch"):
                    return res
                if menu_ready_since is None:
                    menu_ready_since = time.monotonic()
                elif (time.monotonic() - menu_ready_since) >= 0.45:
                    return res
        if time.monotonic() >= deadline:
            return {"picked": None, "disabledMatch": None, "qualityItems": last_quality_items}
        time.sleep(0.06)


def _pick_quality_menu_item(client: Any, tokens: list[str], *, allow_original_fallback: bool, timeout_s: float = 2.5) -> str | None:
    res = _pick_quality_menu_item_detailed(
        client, tokens, allow_original_fallback=allow_original_fallback, timeout_s=timeout_s
    )
    return str(res["picked"]) if res.get("picked") else None


BLOB_CHUNK_THRESHOLD_BYTES = 12_000_000
BLOB_CHUNK_SIZE_BYTES = 6_000_000


def _read_captured_blob_via_pond(
    client: Any,
    *,
    timeout_ms: int,
    fallback_filename: str = "flow_download.bin",
    chunk_size_bytes: int = BLOB_CHUNK_SIZE_BYTES,
) -> tuple[bytes, str, str]:
    """Read an armed Blob download from Pond, automatically streaming in 6MB chunks above 12MB (supports 60MB+ 8K PNGs)."""
    deadline = time.monotonic() + max(5.0, timeout_ms / 1000.0)
    probe_expr = """(async () => {
        const anchors = window.__pondCapture?.anchors;
        if (!anchors || anchors.length === 0) return { ready: false };
        const latest = anchors[anchors.length - 1];
        let blob = window.__pondBlobMap?.get(latest.href);
        if (!blob) {
            const r = await fetch(latest.href);
            blob = await r.blob();
            window.__pondBlobMap = window.__pondBlobMap || new Map();
            window.__pondBlobMap.set(latest.href, blob);
        }
        return {
            ready: true,
            href: latest.href,
            filename: latest.download || '',
            mimeType: blob.type || 'application/octet-stream',
            size: blob.size,
        };
    })()"""

    meta: dict[str, Any] | None = None
    fallback_to_capture_read = False
    while time.monotonic() < deadline:
        try:
            probe = client.eval_expr(probe_expr, main_world=True, timeout_ms=30_000)
        except RuntimeError:
            fallback_to_capture_read = True
            break
        if not isinstance(probe, dict):
            fallback_to_capture_read = True
            break
        if probe.get("ready") and probe.get("href"):
            meta = probe
            break
        time.sleep(0.15)

    if fallback_to_capture_read:
        cap = client.call_cmd(
            "capture_read",
            {"session": POND_SESSION_NAME, "timeout_ms": timeout_ms},
            timeout_ms=timeout_ms + 5_000,
        )
        b64 = str(cap.get("base64") or "")
        if not b64:
            raise RuntimeError("Pond capture_read 返回空载荷。")
        return (
            base64.b64decode(b64),
            str(cap.get("filename") or fallback_filename),
            str(cap.get("mimeType") or "application/octet-stream"),
        )

    if meta is None:
        raise TimeoutError(f"等待 Flow 下载载荷超时 (>{timeout_ms // 1000}s)。")

    href = str(meta["href"])
    total_size = int(meta.get("size") or 0)
    filename = str(meta.get("filename") or fallback_filename)
    mime_type = str(meta.get("mimeType") or "application/octet-stream")

    if total_size <= 0:
        raise RuntimeError("Flow 下载 Blob 为空 (0 bytes)。")

    try:
        buf = bytearray()
        offset = 0
        step_bytes = total_size if total_size <= BLOB_CHUNK_THRESHOLD_BYTES else max(1_000_000, chunk_size_bytes)
        while offset < total_size:
            end = min(total_size, offset + step_bytes)
            b64_part = client.eval_expr(
                f"""(async () => {{
                    const blob = window.__pondBlobMap?.get({json.dumps(href)});
                    if (!blob) throw new Error('Captured blob missing during chunked read');
                    const ab = await blob.slice({offset}, {end}).arrayBuffer();
                    const bytes = new Uint8Array(ab);
                    let bin = '';
                    const sliceStep = 0x8000;
                    for (let i = 0; i < bytes.length; i += sliceStep) {{
                        bin += String.fromCharCode(...bytes.subarray(i, i + sliceStep));
                    }}
                    return btoa(bin);
                }})()""",
                main_world=True,
                timeout_ms=60_000,
            )
            if not b64_part:
                raise RuntimeError(f"分片读取下载载荷失败（offset={offset}/{total_size}）。")
            buf.extend(base64.b64decode(str(b64_part)))
            offset = end
        return bytes(buf), filename, mime_type
    finally:
        try:
            client.eval_expr(
                f"window.__pondBlobMap?.delete({json.dumps(href)}); "
                "if (window.__pondCapture) window.__pondCapture.anchors = [];",
                main_world=True,
                timeout_ms=10_000,
            )
        except RuntimeError:
            pass


def _diff_new_edit_history_step(
    before_steps: list[dict[str, Any]],
    cur_steps: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return a genuinely completed new edit-history step (different /asb/ base URL, no % progress, no error)."""
    before_bases = {_asb_base_url(str(s.get("src") or "")) for s in (before_steps or []) if s.get("src")}
    for step in reversed(cur_steps or []):
        if not isinstance(step, dict):
            continue
        if step.get("hasErr"):
            continue
        txt = str(step.get("text") or "")
        if re.search(r"\b\d{1,3}%", txt):
            continue
        if int(step.get("w") or 0) < 128:
            continue
        base = _asb_base_url(str(step.get("src") or ""))
        if base and base not in before_bases:
            return step
    return None


def _configure_edit_settings_via_pond(
    client: Any,
    *,
    aspect: str,
    model_label: str | None,
    thinking_label: str | None,
    quality: str = "2k",
    max_credits: int | None = None,
) -> dict[str, Any]:
    """Configure Nano Banana 3 inline editor Settings overlay (Original/14 ratios, model, 1k/2k, thinking, credits)."""
    run_batch_via_pond(
        client,
        [
            {"action": "click", "target": 'button[aria-label="Settings trigger"]', "timeout_ms": 10_000},
            {"action": "wait", "target": '.cdk-overlay-container button[aria-label="Select model family"]', "timeout_ms": 10_000},
        ],
        timeout_ms=25_000,
    )
    try:
        st = _read_overlay_settings_state(client)
        resolved_model = _normalize_model_name(str(st.get("modelText") or ""))
        if model_label:
            resolved_model = _select_model_in_overlay(client, model_label, str(st.get("modelText") or ""))
            st = _read_overlay_settings_state(client)

        all_radios = st.get("allRadios") or []
        radio_texts_low = {str(r.get("text") or "").strip().lower() for r in all_radios}
        checked_low = {str(x).strip().lower() for x in (st.get("checkedRadios") or [])}

        # Native 1k / 2k resolution radio
        native_gen_res: str | None = None
        if {"1k", "2k"} & radio_texts_low:
            want_gen_res = "1k" if quality.lower() == "1k" else "2k"
            if want_gen_res in radio_texts_low:
                if want_gen_res not in checked_low:
                    _dom_click_overlay_radio(client, want_gen_res, exact=True)
                    time.sleep(0.08)
                native_gen_res = want_gen_res

        # Aspect ratio: 'original' OR any of the 14 Flow ratios
        want_aspect = (aspect or "original").strip()
        dd_aspect = str(st.get("aspectDropdown") or "")
        if want_aspect.lower() == "original":
            if dd_aspect and "original" not in dd_aspect.lower():
                opened = bool(
                    client.eval_expr(
                        """(() => {
                            const ov = document.querySelector('.cdk-overlay-container');
                            const dd = ov && Array.from(ov.querySelectorAll('button')).find(
                                b => (b.getAttribute('aria-label') || '').startsWith('Aspect ratio:')
                                    || (/arrow_drop_down/.test(b.innerText || '') && /original|\\d+:\\d+/i.test(b.innerText || ''))
                            );
                            if (!dd || dd.disabled) return false;
                            dd.click();
                            return true;
                        })()"""
                    )
                )
                if opened:
                    time.sleep(0.15)
                    client.eval_expr(
                        """(() => {
                            const hit = Array.from(document.querySelectorAll(
                                '.cdk-overlay-container [role="menuitemradio"], .cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="option"]'
                            )).find(el => /original/i.test(el.innerText || ''));
                            if (hit) hit.click();
                            return Boolean(hit);
                        })()"""
                    )
                    time.sleep(0.1)
        else:
            _select_aspect_in_overlay(client, want_aspect, st)

        if thinking_label:
            want_th = thinking_label.strip().lower()
            if not ({"low", "medium", "high"} & radio_texts_low):
                raise RuntimeError(
                    f"THINKING_UNSUPPORTED: 当前图像模型 ({resolved_model or 'default'}) 不支持 --thinking {thinking_label}。"
                )
            if want_th not in checked_low:
                _dom_click_overlay_radio(client, thinking_label, exact=True)
                time.sleep(0.08)

        quoted, _ = _await_stable_credit_quote(client)
        enforce_credit_cap(quoted, max_credits, route="edit-image")
        return {
            "quotedCredits": quoted,
            "resolvedModel": resolved_model or model_label,
            "nativeGenerationResolution": native_gen_res,
        }
    finally:
        try:
            client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Escape"}, timeout_ms=5_000)
            time.sleep(0.08)
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Image & Video Generation Entry Points
# ---------------------------------------------------------------------------


def generate_via_pond(
    client: Any,
    *,
    prompt: str,
    out_arg: str,
    aspect: str,
    aspect_icon: str,
    count: int,
    model_label: str | None,
    thinking_label: str | None,
    quality: str,
    quality_label: str,
    desired_project: str | None,
    timeout_s: int,
    resolve_output_path_fn: Any,
    save_image_to_target_fn: Any,
    save_project_url_fn: Any,
    state_file: Path,
    ref_paths: list[Path] | None = None,
    project_refs: list[str] | None = None,
    use_ref_cache: bool = True,
    accept_rights: bool = False,
    flow_url: str = FLOW_URL,
    max_credits: int | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], str, bool, list[dict[str, Any]]]:
    project_url, warm_hit, trigger_text = _prepare_flow_project_via_pond(
        client,
        desired_project=desired_project,
        flow_url=flow_url,
        save_project_url_fn=save_project_url_fn,
        state_file=state_file,
    )

    cfg_meta = _configure_image_settings_via_pond(
        client,
        trigger_text=trigger_text,
        aspect=aspect,
        aspect_icon=aspect_icon,
        count=count,
        model_label=model_label,
        thinking_label=thinking_label,
        quality=quality,
        max_credits=max_credits,
    )
    if meta_out is not None:
        if cfg_meta.get("quotedCredits") is not None:
            meta_out["quotedCredits"] = cfg_meta["quotedCredits"]
        if cfg_meta.get("resolvedModel"):
            meta_out["resolvedModel"] = cfg_meta["resolvedModel"]
        if cfg_meta.get("nativeGenerationResolution"):
            meta_out["nativeGenerationResolution"] = cfg_meta["nativeGenerationResolution"]

    if not warm_hit and desired_project:
        tile_deadline = time.monotonic() + 10.0
        while time.monotonic() < tile_deadline:
            ready = bool(
                client.eval_expr(
                    "(() => { const img = document.querySelector('flow-image-tile img[src*=\"/asb/\"]'); "
                    "return Boolean((img?.complete && Math.max(img.naturalWidth || 0, img.naturalHeight || 0) >= 256) "
                    "|| (document.body?.innerText || '').includes('Start creating or drop media')); })()"
                )
            )
            if ready:
                break
            time.sleep(0.18)

    clear_prompt_and_refs_via_pond(client)
    attached_refs: list[dict[str, Any]] = []
    if project_refs:
        attached_refs.extend(attach_project_refs_via_pond(client, project_refs, starting_chips=0))
    if ref_paths:
        attached_refs.extend(
            attach_refs_via_pond(
                client,
                ref_paths,
                use_cache=use_ref_cache,
                accept_rights=accept_rights,
                starting_chips=len(attached_refs),
            )
        )

    _scroll_flow_grid_to_top(client)
    ref_tokens_json = json.dumps([str(r.get("token") or "").lower() for r in attached_refs if r.get("token")])
    items_js = f"""(() => {{
        const refToks = {ref_tokens_json};
        return Array.from(document.querySelectorAll('flow-tile-container')).map(tc => {{
            const it = tc.querySelector('flow-image-tile');
            if (!it || tc.querySelector('flow-error-tile')) return null;
            const footer = (tc.querySelector('button.footer-left')?.getAttribute('aria-label') || '').trim().toLowerCase();
            if (footer.startsWith('ref_') || refToks.some(tok => footer.includes(tok))) return null;
            const img = it.querySelector('img[src*="/asb/"]');
            if (!img || !img.complete || Math.max(img.naturalWidth || 0, img.naturalHeight || 0) < 256) return null;
            const src = img.currentSrc || img.src || '';
            if (!src.includes('/asb/')) return null;
            const r = tc.getBoundingClientRect();
            return {{ src, top: r.top, left: r.left }};
        }}).filter(Boolean).sort((a, b) => (Math.round(a.top / 24) - Math.round(b.top / 24)) || (a.left - b.left)).map(x => x.src);
    }})()"""

    before_list: list[str] = []
    before_settle_deadline = time.monotonic() + 8.0
    while True:
        before_raw = client.eval_expr(items_js)
        before_list = [str(s) for s in (before_raw if isinstance(before_raw, list) else []) if s]
        if before_list or time.monotonic() >= before_settle_deadline:
            break
        has_pending_tiles = bool(
            client.eval_expr(
                "Boolean(document.querySelector('flow-tile-container flow-image-tile')) "
                "&& !(document.body?.innerText || '').includes('Start creating or drop media')"
            )
        )
        if not has_pending_tiles:
            break
        time.sleep(0.2)
    before_err_count = int(client.eval_expr("document.querySelectorAll('flow-error-tile').length") or 0)

    client.call_cmd(
        "fill",
        {
            "session": POND_SESSION_NAME,
            "target": 'div[role="textbox"][aria-label="What do you want to create?"]',
            "value": prompt,
        },
        timeout_ms=15_000,
    )

    if attached_refs:
        post_fill_chips = _count_ingredient_chips(client)
        if post_fill_chips != len(attached_refs):
            raise RuntimeError(
                f"填入提示词后参考图 chip 丢失（期望 {len(attached_refs)} 个，实际 {post_fill_chips} 个）。"
            )

    poll_expr = f"""(() => {{
        const items = {items_js};
        const es = document.querySelectorAll('flow-error-tile');
        const errNow = es.length > {before_err_count}
            ? (es[0]?.innerText || 'Generation failed').trim().replace(/\\s+/g, ' ').slice(0, 200)
            : null;
        return {{ items, errNow }};
    }})()"""

    _install_generation_monitor_via_pond(client)
    submitted = False
    try:
        _submit_flow_prompt_via_pond(client, expected_prompt_nonempty=bool(prompt.strip()))
        submitted = True

        deadline = time.monotonic() + timeout_s
        started = time.monotonic()
        new_srcs: list[str] = []
        transient_disconnects = 0
        while time.monotonic() < deadline:
            time.sleep(0.28 if (time.monotonic() - started) < 8.0 else 0.45)
            try:
                snap = client.eval_expr(poll_expr)
                transient_disconnects = 0
            except RuntimeError as exc:
                if "No Pond browser extension is connected" in str(exc) and transient_disconnects < 3:
                    transient_disconnects += 1
                    client.ensure_ready(auto_wake=False, wait_browser_secs=8.0)
                    continue
                if submitted:
                    raise RuntimeError(
                        f"SUBMIT_RECONCILE_REQUIRED: 图像请求已提交但等待期间连接异常 ({exc})；请先核对项目网格后再决定是否重跑。"
                    ) from exc
                raise

            snap = snap if isinstance(snap, dict) else {}
            cur_raw = snap.get("items")
            cur_list = [str(s) for s in (cur_raw if isinstance(cur_raw, list) else []) if s]
            diff = _diff_new_image_tiles(before_list, cur_list, count)
            if len(diff) >= count:
                new_srcs = diff[:count]
                break
            if snap.get("errNow"):
                raise RuntimeError(f"Flow 图像生成失败: {snap['errNow']}")
            net_fail = classify_network_failure(_read_generation_net_events(client))
            if net_fail:
                raise RuntimeError(net_fail[1])

        if len(new_srcs) < count:
            raise TimeoutError(
                f"SUBMIT_RECONCILE_REQUIRED: 生成请求已提交，等待 {count} 张图片超时（>{timeout_s}s，当前 {len(new_srcs)} 张），请核对 Flow 项目避免重复生成。"
            )
    finally:
        _cleanup_generation_monitor_via_pond(client)

    native_gen_res = cfg_meta.get("nativeGenerationResolution")
    q_low = quality.lower()
    is_upscale_download = (q_low in ("4k", "8k")) or (q_low == "2k" and native_gen_res != "2k")
    capture_timeout_ms = (
        300_000 if q_low == "8k" else (240_000 if q_low == "4k" else (180_000 if is_upscale_download else 120_000))
    )
    saved_items: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="pond_flow_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, src in enumerate(new_srcs, start=1):
            _close_overlay_if_open(client)
            base_url = _asb_base_url(src)
            opened_more = bool(
                client.eval_expr(
                    f"""(() => {{
                        const target = {json.dumps(src)};
                        const base = {json.dumps(base_url)};
                        const tc = Array.from(document.querySelectorAll('flow-tile-container')).find(t => {{
                            const img = t.querySelector('flow-image-tile img[src*="/asb/"]');
                            if (!img) return false;
                            const s = img.currentSrc || img.src || '';
                            return s === target || (base && s.split('=')[0] === base);
                        }});
                        if (!tc) return false;
                        tc.scrollIntoView({{ block: 'center' }});
                        const btn = tc.querySelector('button[aria-label="More options"]');
                        if (!btn) return false;
                        btn.click();
                        return true;
                    }})()"""
                )
            )
            used_edit_page = False
            if opened_more:
                if not _await_overlay_download_click(client):
                    _close_overlay_if_open(client)
                    opened_more = False

            if not opened_more:
                escaped_base = base_url.replace("\\", "\\\\").replace('"', '\\"')
                client.click(f'img[src^="{escaped_base}"]', timeout_ms=15_000)
                client.wait_for('button[aria-label="Download media"]', timeout_ms=15_000)
                used_edit_page = True
                client.click('button[aria-label="Download media"]', timeout_ms=15_000)

            client.call_cmd("capture_arm", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
            pick_info = _pick_quality_menu_item_detailed(client, [quality_label], allow_original_fallback=False)
            picked = pick_info.get("picked")
            if not picked:
                q_items = pick_info.get("qualityItems") or []
                enabled_opts = [x["text"] for x in q_items if not x.get("disabled")]
                if pick_info.get("disabledMatch"):
                    _close_overlay_if_open(client)
                    raise RuntimeError(
                        f"DOWNLOAD_QUALITY_UNAVAILABLE: 下载清晰度 '{quality_label}' ({pick_info['disabledMatch']}) 当前不可用 (disabled)，可用项: {enabled_opts}"
                    )
                if q_items:
                    _close_overlay_if_open(client)
                    raise RuntimeError(
                        f"DOWNLOAD_QUALITY_UNAVAILABLE: 下载菜单中不存在 '{quality_label}'，可用项: {enabled_opts}"
                    )
                quality_sel = f'button[role="menuitem"]:has-text("{quality_label}")'
                client.wait_for(quality_sel, timeout_ms=10_000)
                client.click(quality_sel, timeout_ms=15_000)

            raw_bytes, suggested, _ = _read_captured_blob_via_pond(
                client,
                timeout_ms=capture_timeout_ms,
                fallback_filename=f"flow_{idx}.jpg",
            )
            validate_downloaded_media_bytes(raw_bytes, "image")

            raw_tmp = tmp_root / f"raw_{idx}.bin"
            raw_tmp.write_bytes(raw_bytes)

            target_path = resolve_output_path_fn(out_arg, len(new_srcs), idx, suggested)
            width, height = save_image_to_target_fn(raw_tmp, target_path)
            saved_items.append(
                {
                    "path": str(target_path.resolve()),
                    "width": width,
                    "height": height,
                    "bytes": target_path.stat().st_size,
                    "suggestedFilename": suggested,
                }
            )

            _close_overlay_if_open(client)
            if used_edit_page:
                try:
                    client.click(
                        'button[aria-label="Done editing"], button[aria-label="Back button to go to previous page"]',
                        timeout_ms=10_000,
                    )
                except RuntimeError:
                    pass
                time.sleep(0.15)

    return project_url, saved_items, "pond-extension", warm_hit, attached_refs


def edit_image_via_pond(
    client: Any,
    *,
    prompt: str,
    out_arg: str,
    edit_url: str | None = None,
    asset_selector: str | None = None,
    local_image: Path | None = None,
    list_objects_only: bool = False,
    select_object: str | None = None,
    aspect: str = "original",
    model_label: str | None = None,
    thinking_label: str | None = None,
    quality: str = "2k",
    quality_label: str = "2K",
    desired_project: str | None = None,
    timeout_s: int = 150,
    resolve_output_path_fn: Any,
    save_image_to_target_fn: Any,
    save_project_url_fn: Any,
    state_file: Path,
    ref_paths: list[Path] | None = None,
    project_refs: list[str] | None = None,
    use_ref_cache: bool = True,
    accept_rights: bool = False,
    flow_url: str = FLOW_URL,
    max_credits: int | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], str, list[dict[str, Any]]]:
    """Perform multi-turn in-place image editing on Flow's Nano Banana 3 stage editor (/edit/<id>)."""
    if edit_url:
        tabs_res = client.call_cmd("tabs_list", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
        existing_url = _find_session_tab_url(tabs_res)
        if existing_url.rstrip("/") != edit_url.rstrip("/"):
            _navigate_flow_and_wait(
                client,
                edit_url,
                wait_selector='button[aria-label="Download media"], a[href*="accounts"], button:has-text("Create with Flow")',
                timeout_ms=45_000,
            )
        cur_url = str(client.eval_expr("location.href") or "")
        if "accounts.google.com" in cur_url.lower() or "/about" in cur_url.lower():
            raise RuntimeError(f"AUTH_REQUIRED: 日常 Chrome 中未登录 Google Flow ({cur_url})。")
        client.wait_for('button[aria-label="Download media"]', timeout_ms=15_000)
    else:
        project_url, _, _ = _prepare_flow_project_via_pond(
            client,
            desired_project=desired_project,
            flow_url=flow_url,
            save_project_url_fn=save_project_url_fn,
            state_file=state_file,
        )
        sel_raw = (asset_selector or "latest").strip()
        if local_image is not None:
            specs = _ensure_assets_uploaded_via_pond(
                client,
                [local_image],
                open_overlay_fn=lambda: _open_ingredients_overlay(client),
                use_cache=use_ref_cache,
                upload_timeout_s=120,
                accept_rights=accept_rights,
            )
            _close_overlay_if_open(client)
            sp = specs[0]
            sel_raw = sp["token"]
            if meta_out is not None:
                meta_out["uploadedSource"] = {
                    "path": str(sp["path"]),
                    "assetName": sp["stagedName"],
                    "token": sp["token"],
                    "cacheHit": bool(sp["cacheHit"]),
                }
            time.sleep(0.35)

        def _try_click_grid_tile(selector_str: str) -> Any:
            return client.eval_expr(
                f"""(() => {{
                    const sel = {json.dumps(selector_str)};
                    const tiles = Array.from(document.querySelectorAll('flow-tile-container'))
                        .filter(tc => tc.querySelector('flow-image-tile') && !tc.querySelector('flow-error-tile'))
                        .map((tc, idx) => {{
                            const img = tc.querySelector('flow-image-tile img[src*="/asb/"]');
                            const title = (tc.querySelector('button.footer-left')?.getAttribute('aria-label') || '').trim();
                            const r = tc.getBoundingClientRect();
                            return {{ tc, img, title, idx, top: r.top, left: r.left }};
                        }})
                        .filter(x => x.img)
                        .sort((a, b) => (Math.round(a.top / 24) - Math.round(b.top / 24)) || (a.left - b.left));
                    if (!tiles.length) return {{ ok: false, reason: 'NO_IMAGE_TILES' }};
                    let hit = null;
                    if (sel.toLowerCase() === 'latest') {{
                        hit = tiles[0];
                    }} else if (/^\\d+$/.test(sel)) {{
                        const want = Number(sel);
                        if (want >= 0 && want < tiles.length) hit = tiles[want];
                    }} else {{
                        const needle = sel.toLowerCase();
                        hit = tiles.find(t => t.title.toLowerCase().includes(needle)) || null;
                    }}
                    if (!hit) {{
                        return {{ ok: false, reason: 'NOT_FOUND', available: tiles.slice(0, 12).map(t => t.title) }};
                    }}
                    hit.img.click();
                    return {{ ok: true, title: hit.title }};
                }})()"""
            )

        _scroll_flow_grid_to_top(client)
        clicked_tile = _try_click_grid_tile(sel_raw)
        # Fallback for buried cached uploads / older named assets: filter via project grid Search input!
        if not (isinstance(clicked_tile, dict) and clicked_tile.get("ok")) and sel_raw.lower() != "latest" and not sel_raw.isdigit():
            searched = bool(
                client.eval_expr(
                    f"""(() => {{
                        const inp = document.querySelector('input.search-input[aria-label="Search"]');
                        if (!inp) return false;
                        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                        if (setter) setter.call(inp, {json.dumps(sel_raw)});
                        else inp.value = {json.dumps(sel_raw)};
                        inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        return true;
                    }})()"""
                )
            )
            if searched:
                for _ in range(10):
                    time.sleep(0.25)
                    clicked_tile = _try_click_grid_tile(sel_raw)
                    if isinstance(clicked_tile, dict) and clicked_tile.get("ok"):
                        break
                # Clear grid search filter if still on project grid
                if not (isinstance(clicked_tile, dict) and clicked_tile.get("ok")):
                    client.eval_expr(
                        """(() => {
                            const inp = document.querySelector('input.search-input[aria-label="Search"]');
                            if (!inp) return;
                            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                            if (setter) setter.call(inp, '');
                            else inp.value = '';
                            inp.dispatchEvent(new Event('input', { bubbles: true }));
                        })()"""
                    )

        if not (isinstance(clicked_tile, dict) and clicked_tile.get("ok")):
            avail = clicked_tile.get("available") if isinstance(clicked_tile, dict) else []
            raise RuntimeError(
                f"EDIT_ASSET_NOT_FOUND: 未在项目 ({project_url}) 中找到待编辑图片 '{sel_raw}'，可见图片: {avail}"
            )
        client.wait_for('button[aria-label="Download media"]', timeout_ms=15_000)

    resolved_edit_url = str(client.eval_expr("location.href") or edit_url or "")
    edit_tb_sel = 'div[role="textbox"][aria-label="What do you want to change?"]'

    # Wait for the Konva stage action pill ('Edit') or already-open edit prompt box to mount
    try:
        client.wait_for(f'button.stage-action-pill, {edit_tb_sel}', timeout_ms=10_000)
    except RuntimeError:
        pass

    # Open the inline Edit prompt bar if not already open
    already_editing = bool(client.eval_expr(f"Boolean(document.querySelector({json.dumps(edit_tb_sel)}))"))
    if not already_editing:
        clicked_edit = False
        pill_deadline = time.monotonic() + 5.0
        while time.monotonic() < pill_deadline:
            clicked_edit = bool(
                client.eval_expr(
                    """(() => {
                        const b = Array.from(document.querySelectorAll('button.stage-action-pill, button'))
                            .find(e => /^edit\\s+Edit$/i.test((e.innerText || '').trim().replace(/\\s+/g, ' '))
                                || (e.innerText || '').trim() === 'Edit');
                        if (!b || b.disabled) return false;
                        b.click();
                        return true;
                    })()"""
                )
            )
            if clicked_edit:
                break
            time.sleep(0.15)
        if not clicked_edit:
            raise RuntimeError(f"EDIT_UI_UNAVAILABLE: 编辑页 ({resolved_edit_url}) 未找到 'Edit' 按钮。")
        client.wait_for(edit_tb_sel, timeout_ms=10_000)
        time.sleep(0.25)

    # Clear leftover edit prompt / chips cleanly before attaching refs or filling
    clear_prompt_and_refs_via_pond(client)

    # Wait for async object-detection segmentation (button.segment-box) when --select or --list-objects is used
    detected_objects: list[str] = []
    seg_deadline = time.monotonic() + (5.0 if (select_object or list_objects_only) else 0.5)
    want_obj = select_object.strip().lower() if select_object else ""
    while True:
        seg_raw = client.eval_expr(
            "Array.from(document.querySelectorAll('button.segment-box'))"
            ".map(b => (b.getAttribute('aria-label') || '').trim()).filter(Boolean)"
        )
        detected_objects = [str(x) for x in (seg_raw if isinstance(seg_raw, list) else []) if x]
        if list_objects_only:
            if detected_objects and (time.monotonic() + 4.0) >= seg_deadline:
                # Give 0.6s after first box so multi-object detection finishes populating all boxes
                time.sleep(0.6)
                seg_raw2 = client.eval_expr(
                    "Array.from(document.querySelectorAll('button.segment-box'))"
                    ".map(b => (b.getAttribute('aria-label') || '').trim()).filter(Boolean)"
                )
                detected_objects = [str(x) for x in (seg_raw2 if isinstance(seg_raw2, list) else []) if x]
                break
            if time.monotonic() >= seg_deadline:
                break
        elif not select_object:
            if detected_objects or time.monotonic() >= seg_deadline:
                break
        else:
            if any(want_obj in obj.lower() for obj in detected_objects) or time.monotonic() >= seg_deadline:
                break
        time.sleep(0.15)
    if meta_out is not None and detected_objects:
        meta_out["detectedObjects"] = detected_objects

    if list_objects_only:
        final_url = str(client.eval_expr("location.href") or resolved_edit_url)
        return final_url, [], "pond-extension", []

    if select_object:
        picked_obj = client.eval_expr(
            f"""(() => {{
                const want = {json.dumps(want_obj)};
                const boxes = Array.from(document.querySelectorAll('button.segment-box'));
                const hit = boxes.find(b => (b.getAttribute('aria-label') || '').trim().toLowerCase() === want)
                    || boxes.find(b => (b.getAttribute('aria-label') || '').trim().toLowerCase().includes(want));
                if (!hit) return null;
                hit.click();
                return (hit.getAttribute('aria-label') || '').trim();
            }})()"""
        )
        if not picked_obj:
            raise RuntimeError(
                f"OBJECT_NOT_FOUND: 未在图像分割框中找到目标物体 '{select_object}'，已识别物体: {detected_objects}"
            )
        if meta_out is not None:
            meta_out["selectedObject"] = str(picked_obj)
        time.sleep(0.15)

    cfg_meta = _configure_edit_settings_via_pond(
        client,
        aspect=aspect,
        model_label=model_label,
        thinking_label=thinking_label,
        quality=quality,
        max_credits=max_credits,
    )
    if meta_out is not None:
        if cfg_meta.get("quotedCredits") is not None:
            meta_out["quotedCredits"] = cfg_meta["quotedCredits"]
        if cfg_meta.get("resolvedModel"):
            meta_out["resolvedModel"] = cfg_meta["resolvedModel"]
        if cfg_meta.get("nativeGenerationResolution"):
            meta_out["nativeGenerationResolution"] = cfg_meta["nativeGenerationResolution"]

    attached_refs: list[dict[str, Any]] = []
    if project_refs:
        attached_refs.extend(attach_project_refs_via_pond(client, project_refs))
    if ref_paths:
        attached_refs.extend(
            attach_refs_via_pond(
                client,
                ref_paths,
                use_cache=use_ref_cache,
                accept_rights=accept_rights,
                starting_chips=len(attached_refs),
            )
        )

    hist_js = """(() => Array.from(document.querySelectorAll('flow-editor-history-step-image')).map((el, i) => {
        const img = el.querySelector('img');
        return {
            i,
            src: img ? (img.currentSrc || img.src || '') : '',
            w: img ? Math.max(img.naturalWidth || 0, img.naturalHeight || 0) : 0,
            text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
            hasErr: Boolean(el.querySelector('flow-error-tile, .error')),
        };
    }))()"""
    before_hist_raw = client.eval_expr(hist_js)
    before_hist = [x for x in (before_hist_raw if isinstance(before_hist_raw, list) else []) if isinstance(x, dict)]
    before_err_count = int(client.eval_expr("document.querySelectorAll('flow-error-tile').length") or 0)

    client.call_cmd(
        "fill",
        {"session": POND_SESSION_NAME, "target": edit_tb_sel, "value": prompt},
        timeout_ms=15_000,
    )

    poll_edit_js = f"""(() => {{
        const steps = {hist_js};
        const es = document.querySelectorAll('flow-error-tile');
        const errNow = es.length > {before_err_count}
            ? (es[0]?.innerText || 'Edit failed').trim().replace(/\\s+/g, ' ').slice(0, 200)
            : null;
        return {{ steps, errNow }};
    }})()"""

    _install_generation_monitor_via_pond(client)
    submitted = False
    completed_step: dict[str, Any] | None = None
    final_steps_count = len(before_hist)
    try:
        # Submit inside edit prompt box (Enter or Start generation button)
        client.click(edit_tb_sel, timeout_ms=10_000)
        time.sleep(0.08)
        client.call_cmd("press", {"session": POND_SESSION_NAME, "key": "Enter"}, timeout_ms=10_000)
        sub_deadline = time.monotonic() + 2.8
        while time.monotonic() < sub_deadline:
            tb_len = int(
                client.eval_expr(f"(document.querySelector({json.dumps(edit_tb_sel)})?.innerText || '').trim().length") or 0
            )
            cur_len = int(client.eval_expr("document.querySelectorAll('flow-editor-history-step-image').length") or 0)
            if tb_len == 0 or cur_len > len(before_hist):
                submitted = True
                break
            net_fail = classify_network_failure(_read_generation_net_events(client))
            if net_fail:
                raise RuntimeError(net_fail[1])
            time.sleep(0.12)
        if not submitted:
            client.click('button[aria-label="Start generation"]', timeout_ms=10_000)
            sub_deadline2 = time.monotonic() + 2.8
            while time.monotonic() < sub_deadline2:
                tb_len = int(
                    client.eval_expr(f"(document.querySelector({json.dumps(edit_tb_sel)})?.innerText || '').trim().length")
                    or 0
                )
                cur_len = int(client.eval_expr("document.querySelectorAll('flow-editor-history-step-image').length") or 0)
                if tb_len == 0 or cur_len > len(before_hist):
                    submitted = True
                    break
                net_fail = classify_network_failure(_read_generation_net_events(client))
                if net_fail:
                    raise RuntimeError(net_fail[1])
                time.sleep(0.12)
        if not submitted:
            raise RuntimeError("SUBMIT_NOT_ACCEPTED: 已尝试提交编辑指令，但 Flow 编辑器未接受请求。")

        deadline = time.monotonic() + timeout_s
        started = time.monotonic()
        transient_disconnects = 0
        while time.monotonic() < deadline:
            time.sleep(0.35 if (time.monotonic() - started) < 10.0 else 0.55)
            try:
                snap = client.eval_expr(poll_edit_js)
                transient_disconnects = 0
            except RuntimeError as exc:
                if "No Pond browser extension is connected" in str(exc) and transient_disconnects < 3:
                    transient_disconnects += 1
                    client.ensure_ready(auto_wake=False, wait_browser_secs=8.0)
                    continue
                raise RuntimeError(
                    f"SUBMIT_RECONCILE_REQUIRED: 图像编辑请求已提交但等待期间连接异常 ({exc})；请先核对编辑页历史记录。"
                ) from exc
            snap = snap if isinstance(snap, dict) else {}
            cur_steps = [x for x in (snap.get("steps") or []) if isinstance(x, dict)]
            final_steps_count = len(cur_steps)
            hit = _diff_new_edit_history_step(before_hist, cur_steps)
            if hit is not None:
                completed_step = hit
                break
            if snap.get("errNow"):
                raise RuntimeError(f"Flow 图像编辑失败: {snap['errNow']}")
            net_fail = classify_network_failure(_read_generation_net_events(client))
            if net_fail:
                raise RuntimeError(net_fail[1])

        if completed_step is None:
            raise TimeoutError(
                f"SUBMIT_RECONCILE_REQUIRED: 图像编辑已提交，等待新历史步骤超时（>{timeout_s}s），请核对编辑页 ({resolved_edit_url})。"
            )
    finally:
        _cleanup_generation_monitor_via_pond(client)

    if meta_out is not None:
        meta_out["historySteps"] = final_steps_count

    # Download edited image via top-bar 'Download media' + chunked blob streaming
    q_low = quality.lower()
    capture_timeout_ms = 300_000 if q_low == "8k" else (240_000 if q_low == "4k" else 120_000)
    _close_overlay_if_open(client)
    client.eval_expr('document.querySelector(\'button[aria-label="Download media"]\')?.click()')
    time.sleep(0.2)
    client.call_cmd("capture_arm", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
    pick_info = _pick_quality_menu_item_detailed(client, [quality_label], allow_original_fallback=False)
    if not pick_info.get("picked"):
        q_items = pick_info.get("qualityItems") or []
        enabled_opts = [x["text"] for x in q_items if not x.get("disabled")]
        _close_overlay_if_open(client)
        if pick_info.get("disabledMatch"):
            raise RuntimeError(
                f"DOWNLOAD_QUALITY_UNAVAILABLE: 下载清晰度 '{quality_label}' ({pick_info['disabledMatch']}) 当前不可用 (disabled)，可用项: {enabled_opts}"
            )
        raise RuntimeError(f"DOWNLOAD_QUALITY_UNAVAILABLE: 下载菜单中不存在 '{quality_label}'，可用项: {enabled_opts}")

    raw_bytes, suggested, _ = _read_captured_blob_via_pond(
        client,
        timeout_ms=capture_timeout_ms,
        fallback_filename="flow_edited.png",
    )
    validate_downloaded_media_bytes(raw_bytes, "image")
    _close_overlay_if_open(client)

    saved_items: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="pond_flow_edit_") as tmp_dir:
        raw_tmp = Path(tmp_dir) / "edited.bin"
        raw_tmp.write_bytes(raw_bytes)
        target_path = resolve_output_path_fn(out_arg, 1, 1, suggested)
        width, height = save_image_to_target_fn(raw_tmp, target_path)
        saved_items.append(
            {
                "path": str(target_path.resolve()),
                "width": width,
                "height": height,
                "bytes": target_path.stat().st_size,
                "suggestedFilename": suggested,
            }
        )

    final_url = str(client.eval_expr("location.href") or resolved_edit_url)
    return final_url, saved_items, "pond-extension", attached_refs


def generate_video_via_pond(
    client: Any,
    *,
    prompt: str,
    out_arg: str,
    aspect: str,
    resolution: str,
    resolution_explicit: bool = False,
    count: int,
    model_label: str | None,
    download_quality: str,
    desired_project: str | None,
    timeout_s: int,
    resolve_video_output_path_fn: Any,
    save_project_url_fn: Any,
    state_file: Path,
    ref_paths: list[Path] | None = None,
    project_refs: list[str] | None = None,
    start_frame: Path | None = None,
    end_frame: Path | None = None,
    use_ref_cache: bool = True,
    accept_rights: bool = False,
    flow_url: str = FLOW_URL,
    duration_s: int | None = None,
    max_credits: int | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], str, bool, list[dict[str, Any]]]:
    if (ref_paths or project_refs) and (start_frame or end_frame):
        raise RuntimeError("--ref/--project-ref (Ingredients 模式) 与 --start-frame/--end-frame (Frames 模式) 不能同时使用。")
    use_frames_mode = bool(start_frame or end_frame)
    dl_token = VIDEO_DOWNLOAD_TOKEN_MAP.get(download_quality.lower(), "720p")
    default_ext = ".gif" if download_quality.lower() == "gif" else ".mp4"

    project_url, warm_hit, _ = _prepare_flow_project_via_pond(
        client,
        desired_project=desired_project,
        flow_url=flow_url,
        save_project_url_fn=save_project_url_fn,
        state_file=state_file,
    )

    vid_cfg = _configure_video_settings_via_pond(
        client,
        use_frames_mode=use_frames_mode,
        aspect=aspect,
        resolution=resolution,
        resolution_explicit=resolution_explicit,
        count=count,
        model_label=model_label,
        duration_s=duration_s,
        max_credits=max_credits,
    )
    if meta_out is not None:
        if vid_cfg.get("quotedCredits") is not None:
            meta_out["quotedCredits"] = vid_cfg["quotedCredits"]
        if vid_cfg.get("durationSeconds") is not None:
            meta_out["durationSeconds"] = vid_cfg["durationSeconds"]
        if vid_cfg.get("resolvedModel"):
            meta_out["resolvedModel"] = vid_cfg["resolvedModel"]
        if vid_cfg.get("resolvedResolution"):
            meta_out["resolvedResolution"] = vid_cfg["resolvedResolution"]

    clear_prompt_and_refs_via_pond(client)
    if use_frames_mode:
        attached_refs = attach_video_frames_via_pond(
            client,
            start_frame=start_frame,
            end_frame=end_frame,
            use_cache=use_ref_cache,
            accept_rights=accept_rights,
        )
    else:
        attached_refs = []
        if project_refs:
            attached_refs.extend(
                attach_project_refs_via_pond(client, project_refs, starting_chips=0)
            )
        if ref_paths:
            attached_refs.extend(
                attach_refs_via_pond(
                    client,
                    ref_paths,
                    use_cache=use_ref_cache,
                    upload_timeout_s=150,
                    accept_rights=accept_rights,
                    starting_chips=len(attached_refs),
                )
            )

    ref_tokens_json = json.dumps([str(r.get("token") or "").lower() for r in attached_refs if r.get("token")])
    list_video_js = f"""(() => {{
        const refToks = {ref_tokens_json};
        return Array.from(document.querySelectorAll('flow-tile-container')).map(tc => {{
            if (!tc.querySelector('flow-video-tile') || tc.querySelector('flow-error-tile')) return null;
            if (!tc.querySelector('button[aria-label="More options"]')) return null;
            const title = tc.querySelector('button.footer-left')?.getAttribute('aria-label') || '';
            const lowTitle = title.toLowerCase();
            if (lowTitle.startsWith('ref_') || refToks.some(tok => lowTitle.includes(tok))) return null;
            const txt = (tc.innerText || '').trim();
            const hasRes = /\\b(270p|360p|480p|720p|1080p|2k|4k)\\b/i.test(txt);
            const v = tc.querySelector('video');
            const img = tc.querySelector('img[src*="/asb/"]');
            const vSrc = (v && (v.currentSrc || v.src || '').includes('/asb/')) ? (v.currentSrc || v.src) : '';
            const iSrc = (img && Math.max(img.naturalWidth || 0, img.naturalHeight || 0) >= 128 && (img.currentSrc || img.src || '').includes('/asb/')) ? (img.currentSrc || img.src) : '';
            const key = iSrc || vSrc;
            const isGenerated = hasRes || Boolean(vSrc) || !/\\.(mp4|mov|m4v|avi|3gp)$/i.test(lowTitle);
            if (!key || !isGenerated) return null;
            return {{
                key,
                src: vSrc || iSrc,
                imgSrc: iSrc,
                vidSrc: vSrc,
                title,
                width: (v && v.videoWidth) ? v.videoWidth : 0,
                height: (v && v.videoHeight) ? v.videoHeight : 0,
                duration: (v && v.duration && isFinite(v.duration)) ? v.duration : 0,
            }};
        }}).filter(Boolean);
    }})()"""
    before_raw = client.eval_expr(list_video_js)
    before_items = [item for item in (before_raw if isinstance(before_raw, list) else []) if isinstance(item, dict)]
    before_srcs: set[str] = set()
    for item in before_items:
        for field in ("key", "imgSrc", "vidSrc"):
            val = str(item.get(field) or "")
            if val:
                before_srcs.add(val)
    before_err_count = int(client.eval_expr("document.querySelectorAll('flow-error-tile').length") or 0)

    client.call_cmd(
        "fill",
        {
            "session": POND_SESSION_NAME,
            "target": 'div[role="textbox"][aria-label="What do you want to create?"]',
            "value": prompt,
        },
        timeout_ms=15_000,
    )

    if attached_refs and not use_frames_mode:
        post_fill_chips = _count_ingredient_chips(client)
        if post_fill_chips != len(attached_refs):
            raise RuntimeError(
                f"填入视频提示词后参考素材 chip 丢失（期望 {len(attached_refs)} 个，实际 {post_fill_chips} 个）。"
            )

    poll_video_expr = f"""(() => {{
        const items = {list_video_js};
        const es = document.querySelectorAll('flow-error-tile');
        const errNow = es.length > {before_err_count}
            ? (es[0]?.innerText || 'Generation failed').trim().replace(/\\s+/g, ' ').slice(0, 200)
            : null;
        return {{ items, errNow }};
    }})()"""

    _install_generation_monitor_via_pond(client)
    submitted = False
    try:
        _submit_flow_prompt_via_pond(client, expected_prompt_nonempty=bool(prompt.strip()))
        submitted = True

        deadline = time.monotonic() + timeout_s
        started = time.monotonic()
        new_videos: list[dict[str, Any]] = []
        transient_disconnects = 0
        while time.monotonic() < deadline:
            time.sleep(0.85 if (time.monotonic() - started) < 20.0 else 1.2)
            try:
                snap = client.eval_expr(poll_video_expr)
                transient_disconnects = 0
            except RuntimeError as exc:
                if "No Pond browser extension is connected" in str(exc) and transient_disconnects < 3:
                    transient_disconnects += 1
                    client.ensure_ready(auto_wake=False, wait_browser_secs=8.0)
                    continue
                if submitted:
                    raise RuntimeError(
                        f"SUBMIT_RECONCILE_REQUIRED: 视频请求已提交但等待期间连接异常 ({exc})；请先核对项目网格避免双倍扣费。"
                    ) from exc
                raise

            snap = snap if isinstance(snap, dict) else {}
            cur_raw = snap.get("items")
            cur_list = [item for item in (cur_raw if isinstance(cur_raw, list) else []) if isinstance(item, dict)]
            diff = _diff_new_video_tiles(before_items, before_srcs, cur_list, count)
            if len(diff) >= count:
                new_videos = diff[:count]
                break
            if snap.get("errNow"):
                raise RuntimeError(f"Flow 视频生成失败: {snap['errNow']}")
            net_fail = classify_network_failure(_read_generation_net_events(client))
            if net_fail:
                raise RuntimeError(net_fail[1])

        if len(new_videos) < count:
            raise TimeoutError(
                f"SUBMIT_RECONCILE_REQUIRED: 视频生成请求已提交，等待 {count} 个视频超时（>{timeout_s}s，当前 {len(new_videos)} 个），请先用 list-assets 检查避免重复扣费。"
            )
    finally:
        _cleanup_generation_monitor_via_pond(client)

    capture_timeout_ms = 300_000 if download_quality.lower() in ("1080p", "4k") else 180_000
    saved_items: list[dict[str, Any]] = []
    for idx, meta in enumerate(new_videos, start=1):
        key = str(meta.get("key") or meta.get("src") or "")
        img_hint = str(meta.get("imgSrc") or "")
        vid_hint = str(meta.get("vidSrc") or "")
        title_hint = str(meta.get("title") or "")
        _close_overlay_if_open(client)

        opened_more = bool(
            client.eval_expr(
                f"""(() => {{
                    const hints = new Set([{json.dumps(key)}, {json.dumps(img_hint)}, {json.dumps(vid_hint)}].filter(Boolean));
                    const titleHint = {json.dumps(title_hint)};
                    const tiles = Array.from(document.querySelectorAll('flow-tile-container'))
                        .filter(tc => tc.querySelector('flow-video-tile') && !tc.querySelector('flow-error-tile'));
                    let tc = tiles.find(t => {{
                        const img = t.querySelector('img[src*="/asb/"]');
                        const vid = t.querySelector('video');
                        const isrc = img ? (img.currentSrc || img.src || '') : '';
                        const vsrc = vid ? (vid.currentSrc || vid.src || '') : '';
                        return (isrc && hints.has(isrc)) || (vsrc && hints.has(vsrc));
                    }});
                    if (!tc && titleHint) {{
                        const matches = tiles.filter(t => (t.querySelector('button.footer-left')?.getAttribute('aria-label') || '') === titleHint);
                        if (matches.length === 1) tc = matches[0];
                    }}
                    const btn = tc?.querySelector('button[aria-label="More options"]');
                    if (!btn) return false;
                    btn.click();
                    return true;
                }})()"""
            )
        )
        if opened_more and not _await_overlay_download_click(client):
            _close_overlay_if_open(client)
            opened_more = False

        used_edit_page = False
        if not opened_more:
            try:
                css_src = key.replace("\\", "\\\\").replace('"', '\\"')
                client.click(f'flow-video-tile img[src="{css_src}"], video[src="{css_src}"]', timeout_ms=10_000)
            except RuntimeError:
                client.click("flow-video-tile", timeout_ms=10_000)
            client.wait_for('button[aria-label="Download media"]', timeout_ms=15_000)
            used_edit_page = True
            client.click('button[aria-label="Download media"]', timeout_ms=15_000)

        client.call_cmd("capture_arm", {"session": POND_SESSION_NAME}, timeout_ms=10_000)
        pick_info = _pick_quality_menu_item_detailed(
            client,
            [dl_token],
            allow_original_fallback=(dl_token != "270p"),
        )
        picked = pick_info.get("picked")
        if not picked:
            q_items = pick_info.get("qualityItems") or []
            enabled_opts = [x["text"] for x in q_items if not x.get("disabled")]
            _close_overlay_if_open(client)
            if pick_info.get("disabledMatch"):
                raise RuntimeError(
                    f"DOWNLOAD_QUALITY_UNAVAILABLE: 视频清晰度 '{dl_token}' ({pick_info['disabledMatch']}) 当前不可用 (disabled)，可用项: {enabled_opts}"
                )
            raise RuntimeError(f"DOWNLOAD_QUALITY_UNAVAILABLE: 未在 Flow 视频下载菜单中找到清晰度 '{dl_token}'，可用项: {enabled_opts}")

        raw_bytes, suggested, mime_type = _read_captured_blob_via_pond(
            client,
            timeout_ms=capture_timeout_ms,
            fallback_filename=f"flow_video_{idx}{default_ext}",
        )
        validate_downloaded_media_bytes(raw_bytes, "video")

        target_path = resolve_video_output_path_fn(out_arg, len(new_videos), idx, suggested, default_ext)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(raw_bytes)

        vid_w = int(meta.get("width") or 0)
        vid_h = int(meta.get("height") or 0)
        vid_dur = float(meta.get("duration") or 0.0)
        if (vid_w <= 0 or vid_dur <= 0.0) and default_ext == ".mp4":
            try:
                probe_proc = subprocess.run(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "stream=width,height:format=duration",
                        "-of",
                        "json",
                        str(target_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if probe_proc.returncode == 0 and probe_proc.stdout.strip():
                    pdata = json.loads(probe_proc.stdout)
                    streams = pdata.get("streams") or []
                    if streams:
                        vid_w = vid_w or int(streams[0].get("width") or 0)
                        vid_h = vid_h or int(streams[0].get("height") or 0)
                    fmt_dur = (pdata.get("format") or {}).get("duration")
                    if fmt_dur and vid_dur <= 0.0:
                        vid_dur = float(fmt_dur)
            except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                pass

        saved_items.append(
            {
                "path": str(target_path.resolve()),
                "width": vid_w,
                "height": vid_h,
                "durationSeconds": round(vid_dur, 2),
                "bytes": len(raw_bytes),
                "mimeType": str(mime_type or ("image/gif" if default_ext == ".gif" else "video/mp4")),
                "downloadMenuPicked": str(picked),
                "suggestedFilename": suggested,
            }
        )

        _close_overlay_if_open(client)
        if used_edit_page:
            try:
                client.click(
                    'button[aria-label="Done editing"], button[aria-label="Back button to go to previous page"]',
                    timeout_ms=10_000,
                )
            except RuntimeError:
                pass
            time.sleep(0.15)

    return project_url, saved_items, "pond-extension", warm_hit, attached_refs
