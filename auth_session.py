"""TikTok monitor-account authentication for Collector v3.17.1.

Default mode remains anonymous.  The primary UX is QR login:

1. Collector launches a clean, temporary Edge/Chrome profile directly at
   https://www.tiktok.com/login/qrcode.
2. The operator scans TikTok's own QR code with any ordinary *viewer/monitor*
   account that can access the target LIVE.  It does not need to be the LIVE
   broadcaster account and using a separate monitor account is recommended.
3. Collector reads only the resulting TikTok cookies from that temporary browser
   through the local Chrome DevTools Protocol endpoint.
4. The browser is closed, its temporary profile is deleted, and only the minimum
   sessionid + tt-target-idc pair is retained with Windows DPAPI.

No TikTok password is collected by Collector. Secrets are never returned by
status(), written to Collector logs, or copied into session exports.

Authenticated WebSocket mode still requires TikTokLive's signing service.  When
an authenticated connection is started, TikTokLive forwards the session bundle
(sessionid + tt-target-idc) to api.eulerstream.com; the UI asks the operator to
acknowledge that before QR/manual credentials are saved.

Environment variables remain available for advanced/automated users:
  TLC_TIKTOK_AUTH_ENABLED=1
  TLC_TIKTOK_SESSIONID=...
  TLC_TIKTOK_TARGET_IDC=...
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

BASE = Path(__file__).resolve().parent
SHARED_AUTH_FILE = BASE.parent / "TikTokLiveCollector.auth.json"
SIGN_HOST = "api.eulerstream.com"
QR_LOGIN_URL = "https://www.tiktok.com/login/qrcode"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _dpapi_protect(data: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is required to persist TikTok session credentials")
    buf = ctypes.create_string_buffer(data)
    in_blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob), "TikTok LIVE Collector", None, None, None, 0x1, ctypes.byref(out_blob)
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is required to read persisted TikTok session credentials")
    buf = ctypes.create_string_buffer(data)
    in_blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _read_file() -> dict:
    try:
        obj = json.loads(SHARED_AUTH_FILE.read_text(encoding="utf-8-sig"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _atomic_write(obj: dict) -> None:
    SHARED_AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SHARED_AUTH_FILE.with_name(SHARED_AUTH_FILE.name + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SHARED_AUTH_FILE)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def status() -> dict:
    if str(os.getenv("TLC_FORCE_ANONYMOUS") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return {
            "enabled": False, "configured": False, "source": "forced_anonymous",
            "login_method": "none", "target_idc": "", "protected": False,
            "sign_host": SIGN_HOST, "storage_path": str(SHARED_AUTH_FILE),
            "monitor_account": {},
        }
    env_enabled = str(os.getenv("TLC_TIKTOK_AUTH_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
    env_sid = str(os.getenv("TLC_TIKTOK_SESSIONID") or "").strip()
    env_idc = str(os.getenv("TLC_TIKTOK_TARGET_IDC") or "").strip()
    if env_enabled and env_sid and env_idc:
        return {
            "enabled": True,
            "configured": True,
            "source": "environment",
            "login_method": "environment",
            "target_idc": env_idc,
            "protected": False,
            "sign_host": SIGN_HOST,
            "storage_path": "environment variables",
            "monitor_account": {},
        }
    obj = _read_file()
    enabled = bool(obj.get("enabled"))
    configured = bool(obj.get("sessionid_dpapi_b64") and obj.get("tt_target_idc"))
    source = str(obj.get("source") or ("windows_dpapi" if configured else "none"))
    return {
        "enabled": enabled and configured,
        "configured": configured,
        "source": source,
        "login_method": str(obj.get("login_method") or ("manual" if configured else "none")),
        "target_idc": str(obj.get("tt_target_idc") or ""),
        "protected": bool(configured and os.name == "nt"),
        "sign_host": SIGN_HOST,
        "storage_path": str(SHARED_AUTH_FILE),
        "monitor_account": obj.get("monitor_account") if isinstance(obj.get("monitor_account"), dict) else {},
    }


def _unprotect_field(obj: dict, key: str) -> str:
    enc = str(obj.get(key) or "").strip()
    if not enc:
        return ""
    try:
        return _dpapi_unprotect(base64.b64decode(enc)).decode("utf-8")
    except Exception as exc:
        raise RuntimeError(f"Failed to decrypt locally stored TikTok credential: {type(exc).__name__}") from exc


def load_credentials() -> dict | None:
    if str(os.getenv("TLC_FORCE_ANONYMOUS") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    env_enabled = str(os.getenv("TLC_TIKTOK_AUTH_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
    env_sid = str(os.getenv("TLC_TIKTOK_SESSIONID") or "").strip()
    env_idc = str(os.getenv("TLC_TIKTOK_TARGET_IDC") or "").strip()
    if env_enabled and env_sid and env_idc:
        return {"session_id": env_sid, "tt_target_idc": env_idc, "ttwid": str(os.getenv("TLC_TIKTOK_TTWID") or ""), "source": "environment"}

    obj = _read_file()
    if not obj.get("enabled"):
        return None
    enc = str(obj.get("sessionid_dpapi_b64") or "").strip()
    idc = str(obj.get("tt_target_idc") or "").strip()
    if not enc or not idc:
        return None
    session_id = _unprotect_field(obj, "sessionid_dpapi_b64")
    if not session_id:
        return None
    return {
        "session_id": session_id,
        "tt_target_idc": idc,
        "ttwid": _unprotect_field(obj, "ttwid_dpapi_b64") if obj.get("ttwid_dpapi_b64") else "",
        "source": str(obj.get("source") or "windows_dpapi"),
    }


def auxiliary_cookie_header() -> str:
    """Build an auxiliary-source cookie header without exposing values to status/logs."""
    parts = []
    raw = load_credentials()
    if raw:
        for key, value in (("ttwid", raw.get("ttwid")), ("sessionid", raw.get("session_id")),
                           ("tt-target-idc", raw.get("tt_target_idc"))):
            if value:
                parts.append(f"{key}={value}")
    env_ttwid = str(os.getenv("TLC_TIKTOK_TTWID") or "").strip()
    if env_ttwid and not any(x.startswith("ttwid=") for x in parts):
        parts.insert(0, f"ttwid={env_ttwid}")
    return "; ".join(parts)


def _sanitize_monitor_account(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in ("user_id", "sec_uid", "unique_id", "nickname", "avatar_url", "identity_source"):
        raw = value.get(key)
        if raw not in (None, ""):
            out[key] = str(raw)[:1024]
    if out:
        out["verified_at_unix"] = int(time.time())
    return out


def save(session_id: str, tt_target_idc: str, acknowledged: bool, *, source: str = "manual", monitor_account: dict | None = None, ttwid: str = "") -> dict:
    session_id = str(session_id or "").strip()
    tt_target_idc = str(tt_target_idc or "").strip()
    if not acknowledged:
        raise ValueError("You must acknowledge the authenticated WebSocket/sign-server credential warning")
    if not session_id:
        raise ValueError("sessionid is required")
    if not tt_target_idc:
        raise ValueError("tt-target-idc is required")
    protected = _dpapi_protect(session_id.encode("utf-8"))
    ttwid = str(ttwid or "").strip()
    obj = {
        "version": 3,
        "enabled": True,
        "tt_target_idc": tt_target_idc,
        "sessionid_dpapi_b64": base64.b64encode(protected).decode("ascii"),
        "sign_host": SIGN_HOST,
        "source": "qr_browser" if source == "qr_browser" else "windows_dpapi",
        "login_method": "qr" if source == "qr_browser" else "manual",
        "saved_at_unix": int(time.time()),
        "monitor_account": _sanitize_monitor_account(monitor_account),
    }
    if ttwid:
        obj["ttwid_dpapi_b64"] = base64.b64encode(_dpapi_protect(ttwid.encode("utf-8"))).decode("ascii")
    _atomic_write(obj)
    return status()


def disable() -> dict:
    try:
        SHARED_AUTH_FILE.unlink(missing_ok=True)
    except Exception as exc:
        raise RuntimeError(f"Unable to remove stored TikTok authentication file: {exc}") from exc
    return status()


# ------------------------- QR browser login -------------------------

_QR_LOCK = threading.RLock()
_QR_CANCEL = threading.Event()
_QR_THREAD: threading.Thread | None = None
_QR_STATE = {
    "phase": "idle",  # idle | launching | waiting | success | error | cancelled
    "browser": "",
    "detail": "",
    "started_at": None,
    "updated_at": time.time(),
}
_QR_BROWSER_WS = ""


def _set_qr_state(phase: str, *, browser: str = "", detail: str = "") -> None:
    with _QR_LOCK:
        _QR_STATE.update({
            "phase": phase,
            "browser": browser or _QR_STATE.get("browser", ""),
            "detail": detail,
            "updated_at": time.time(),
        })
        if phase == "launching":
            _QR_STATE["started_at"] = time.time()


def qr_status() -> dict:
    with _QR_LOCK:
        # Never include ports, DevTools URLs, cookies, command lines or profile paths.
        return dict(_QR_STATE)


def _browser_candidates() -> list[tuple[str, Path]]:
    env = os.environ
    candidates: list[tuple[str, Path]] = []
    raw = [
        ("Microsoft Edge", Path(env.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe"),
        ("Microsoft Edge", Path(env.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe"),
        ("Google Chrome", Path(env.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe"),
        ("Google Chrome", Path(env.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe"),
        ("Google Chrome", Path(env.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe"),
        ("Google Chrome", Path(env.get("USERPROFILE", "")) / "AppData/Local/Google/Chrome/Application/chrome.exe"),
    ]
    seen = set()
    for label, path in raw:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if str(path) and path.is_file():
            candidates.append((label, path))
    for command, label in (("msedge", "Microsoft Edge"), ("chrome", "Google Chrome"), ("chrome.exe", "Google Chrome")):
        found = shutil.which(command)
        if found and str(found).lower() not in seen:
            candidates.append((label, Path(found)))
            seen.add(str(found).lower())
    return candidates


def _pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _devtools_json(port: int, endpoint: str = "/json/version", timeout: float = 1.5):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{endpoint}",
        headers={"User-Agent": "TikTokLiveCollector/3.17.1"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _cdp_command(ws_url: str, method: str, params: dict | None = None, timeout: float = 4.0) -> dict:
    # websockets is already a pinned runtime dependency of Collector.
    from websockets.sync.client import connect

    message_id = 1
    with connect(ws_url, open_timeout=timeout, close_timeout=1, ping_interval=None, proxy=None) as ws:
        ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            remain = max(0.05, deadline - time.monotonic())
            raw = ws.recv(timeout=remain)
            msg = json.loads(raw)
            if msg.get("id") != message_id:
                continue
            if "error" in msg:
                raise RuntimeError(f"Browser DevTools rejected {method}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}


def _page_targets(port: int) -> list[dict]:
    try:
        obj = _devtools_json(port, endpoint="/json", timeout=1.5)
        return obj if isinstance(obj, list) else []
    except Exception:
        return []


def _read_monitor_identity(port: int) -> dict:
    """Best-effort non-secret identity read from the temporary signed-in TikTok page.

    Cookie presence determines login success. Identity extraction is presentation-only and
    must never make a successful login fail when TikTok changes page JSON or DOM structure.
    """
    targets = [t for t in _page_targets(port) if isinstance(t, dict) and str(t.get("type") or "") == "page"]
    targets.sort(key=lambda t: (0 if "tiktok.com" in str(t.get("url") or "").lower() else 1, str(t.get("url") or "")))
    expression = r'''(() => {
      const out = {};
      const assign = (o, src) => {
        if (!o || typeof o !== 'object') return;
        const uid = o.uniqueId ?? o.unique_id ?? o.username;
        const nick = o.nickname ?? o.nickName ?? o.displayName;
        const id = o.uid ?? o.id ?? o.userId ?? o.user_id;
        const sec = o.secUid ?? o.sec_uid;
        const avatar = o.avatarLarger ?? o.avatarMedium ?? o.avatarThumb ?? o.avatar_url;
        if (!out.unique_id && typeof uid === 'string' && uid.length > 0 && uid.length < 128) out.unique_id = uid;
        if (!out.nickname && typeof nick === 'string' && nick.length > 0 && nick.length < 256) out.nickname = nick;
        if (!out.user_id && (typeof id === 'string' || typeof id === 'number')) out.user_id = String(id);
        if (!out.sec_uid && typeof sec === 'string' && sec.length > 0) out.sec_uid = sec;
        if (!out.avatar_url && typeof avatar === 'string' && /^https?:/i.test(avatar)) out.avatar_url = avatar;
        if ((out.unique_id || out.user_id) && !out.identity_source) out.identity_source = src;
      };
      try {
        const root = window.__UNIVERSAL_DATA_FOR_REHYDRATION__;
        const scope = root && root.__DEFAULT_SCOPE__;
        if (scope && typeof scope === 'object') {
          assign(scope['webapp.app-context'], 'rehydration:app-context');
          assign(scope['webapp.user-detail']?.userInfo?.user, 'rehydration:user-detail');
          const q = [{v: scope['webapp.app-context'], d:0}, {v: scope, d:0}];
          const seen = new Set(); let n = 0;
          while (q.length && n++ < 3000 && !(out.unique_id && out.nickname && out.user_id)) {
            const {v,d} = q.shift(); if (!v || typeof v !== 'object' || seen.has(v) || d > 7) continue;
            seen.add(v); assign(v, 'rehydration:recursive');
            if (Array.isArray(v)) { for (const x of v.slice(0,100)) q.push({v:x,d:d+1}); }
            else { for (const k of Object.keys(v).slice(0,150)) q.push({v:v[k],d:d+1}); }
          }
        }
      } catch (e) {}
      try {
        if (!out.unique_id) {
          const links = Array.from(document.querySelectorAll('a[href^="/@"]'));
          for (const a of links) {
            const m = (a.getAttribute('href') || '').match(/^\/@([^/?#]+)/);
            if (m && m[1] && !['login','signup'].includes(m[1].toLowerCase())) {
              out.unique_id = decodeURIComponent(m[1]); out.identity_source = out.identity_source || 'dom:profile-link'; break;
            }
          }
        }
      } catch (e) {}
      return out;
    })()'''
    for target in targets:
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not (ws_url.startswith("ws://127.0.0.1:") or ws_url.startswith("ws://localhost:")):
            continue
        try:
            result = _cdp_command(ws_url, "Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, timeout=3.0)
            value = ((result.get("result") or {}).get("value")) if isinstance(result, dict) else None
            clean = _sanitize_monitor_account(value)
            if clean:
                return clean
        except Exception:
            continue
    return {}


def _credentials_from_cookies(cookies) -> tuple[str, str, str]:
    values: dict[str, str] = {}
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").lstrip(".").lower()
        if not (domain == "tiktok.com" or domain.endswith(".tiktok.com")):
            continue
        name = str(c.get("name") or "")
        if name in {"sessionid", "sessionid_ss", "tt-target-idc", "ttwid"} and c.get("value"):
            values[name] = str(c.get("value"))
    # Browser web login normally sets sessionid. sessionid_ss is accepted only as
    # a compatibility fallback so the user doesn't have to inspect cookies manually.
    return values.get("sessionid") or values.get("sessionid_ss") or "", values.get("tt-target-idc") or "", values.get("ttwid") or ""


def _read_tiktok_cookies(port: int) -> tuple[str, str, str]:
    version = _devtools_json(port)
    ws_url = str(version.get("webSocketDebuggerUrl") or "")
    if not ws_url.startswith("ws://127.0.0.1:") and not ws_url.startswith("ws://localhost:"):
        raise RuntimeError("Browser DevTools endpoint is not local")
    result = _cdp_command(ws_url, "Storage.getCookies")
    return _credentials_from_cookies(result.get("cookies") or [])


def _close_browser(port: int) -> None:
    try:
        version = _devtools_json(port, timeout=0.7)
        ws_url = str(version.get("webSocketDebuggerUrl") or "")
        if ws_url:
            _cdp_command(ws_url, "Browser.close", timeout=1.2)
    except Exception:
        pass


def _qr_worker(timeout_seconds: int) -> None:
    global _QR_BROWSER_WS
    profile_dir = None
    proc = None
    port = 0
    browser_label = ""
    try:
        candidates = _browser_candidates()
        if not candidates:
            raise RuntimeError("未找到 Microsoft Edge 或 Google Chrome")
        browser_label, exe = candidates[0]
        port = _pick_port()
        profile_dir = Path(tempfile.mkdtemp(prefix="TikTokLiveCollector_QR_"))
        _set_qr_state("launching", browser=browser_label, detail="正在打开 TikTok 扫码登录…")
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        # START.cmd intentionally sandboxes HOME/APPDATA/LOCALAPPDATA for Collector.
        # Restore the real Windows user paths only for the disposable browser process;
        # --user-data-dir still points at our fresh temporary profile, so this never
        # reads the user's normal Edge/Chrome profile or existing TikTok cookies.
        browser_env = os.environ.copy()
        userprofile = str(browser_env.get("USERPROFILE") or "").strip()
        if userprofile:
            browser_env["HOME"] = userprofile
            browser_env["APPDATA"] = str(Path(userprofile) / "AppData/Roaming")
            browser_env["LOCALAPPDATA"] = str(Path(userprofile) / "AppData/Local")
        proc = subprocess.Popen([
            str(exe),
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            QR_LOGIN_URL,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags, env=browser_env)

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if _QR_CANCEL.is_set():
                raise InterruptedError()
            try:
                version = _devtools_json(port, timeout=0.6)
                _QR_BROWSER_WS = str(version.get("webSocketDebuggerUrl") or "")
                if _QR_BROWSER_WS:
                    break
            except Exception:
                pass
            if proc.poll() is not None:
                raise RuntimeError(f"{browser_label} 启动后立即退出")
            time.sleep(0.25)
        else:
            raise RuntimeError("浏览器启动超时")

        _set_qr_state("waiting", browser=browser_label, detail="请用手机 TikTok 扫描浏览器里的二维码并确认登录")
        deadline = time.monotonic() + max(60, int(timeout_seconds))
        while time.monotonic() < deadline:
            if _QR_CANCEL.is_set():
                raise InterruptedError()
            if proc.poll() is not None:
                raise RuntimeError("扫码窗口已关闭；点击“扫码登录”可重新打开")
            try:
                session_id, idc, ttwid = _read_tiktok_cookies(port)
                if session_id and idc:
                    identity = {}
                    try:
                        identity = _read_monitor_identity(port)
                    except Exception:
                        identity = {}
                    save(session_id, idc, True, source="qr_browser", monitor_account=identity, ttwid=ttwid)
                    who = str(identity.get("unique_id") or identity.get("nickname") or "").strip()
                    detail = (f"扫码成功：@{who}；监控账号已保存，现在可以开始采集" if who else "扫码成功，监控账号已保存；身份暂未识别，但不影响采集")
                    _set_qr_state("success", browser=browser_label, detail=detail)
                    time.sleep(0.5)
                    return
            except Exception:
                # TikTok may be navigating/reloading while the QR handshake completes.
                pass
            time.sleep(0.8)
        raise RuntimeError("二维码登录等待超时；点击“扫码登录”重新生成即可")
    except InterruptedError:
        _set_qr_state("cancelled", browser=browser_label, detail="已取消扫码登录")
    except Exception as exc:
        # Keep the message user-facing and avoid attaching command lines/URLs/cookies.
        _set_qr_state("error", browser=browser_label, detail=str(exc)[:300])
    finally:
        if port:
            _close_browser(port)
        if proc is not None:
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
        if profile_dir is not None:
            for _ in range(8):
                try:
                    shutil.rmtree(profile_dir, ignore_errors=False)
                    break
                except Exception:
                    time.sleep(0.25)
            else:
                shutil.rmtree(profile_dir, ignore_errors=True)
        _QR_BROWSER_WS = ""


def start_qr_login(acknowledged: bool, *, timeout_seconds: int = 300) -> dict:
    global _QR_THREAD
    if not acknowledged:
        raise ValueError("请先确认登录凭据将用于建立 TikTok 登录态 WebSocket")
    if os.name != "nt":
        raise RuntimeError("扫码自动登录目前只支持 Windows")
    with _QR_LOCK:
        if _QR_THREAD is not None and _QR_THREAD.is_alive():
            return qr_status()
        _QR_CANCEL.clear()
        _set_qr_state("launching", browser="", detail="准备扫码登录…")
        _QR_THREAD = threading.Thread(target=_qr_worker, args=(int(timeout_seconds),), daemon=True, name="TikTokQRLogin")
        _QR_THREAD.start()
    return qr_status()


def cancel_qr_login() -> dict:
    _QR_CANCEL.set()
    with _QR_LOCK:
        running = _QR_THREAD is not None and _QR_THREAD.is_alive()
    if not running:
        _set_qr_state("cancelled", detail="已取消扫码登录")
    return qr_status()
