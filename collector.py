import asyncio
import base64
import ctypes
import csv
import gzip
import hashlib
import json
import logging
import os
import re
import signal
import shutil
import sys
import threading
import time
import traceback
import unicodedata
import msvcrt
from collections import Counter, deque
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from treasure_forensics import (
    classify_method as classify_treasure_method,
    decode_webcast_envelope as forensic_decode_webcast_envelope,
    profile_payload as forensic_profile_payload,
    correlate_envelope_amount_state as forensic_correlate_envelope_amount_state,
    target_integer_hits as forensic_target_integer_hits,
    legacy_portal_compat as forensic_legacy_portal_compat,
)

from TikTokLive import TikTokLiveClient
from connection_transport import ConnectionTransport, status_code, safe_error
from TikTokLive.events import (
    ConnectEvent,
    DisconnectEvent,
    CommentEvent,
    GiftEvent,
    JoinEvent,
    LikeEvent,
    ShareEvent,
    FollowEvent,
    UnknownEvent,
)

try:
    from TikTokLive.events import EnvelopeEvent
except Exception:
    EnvelopeEvent = None

try:
    from TikTokLive.events import EmoteChatEvent, WebsocketResponseEvent
except Exception:
    EmoteChatEvent = None
    WebsocketResponseEvent = None

# TikTok room/system notices. Keep these optional so v2.24.0 can run on the
# existing 6.x runtime while automatically using richer event classes when available.
try:
    import TikTokLive.events as _tl_events
except Exception:
    _tl_events = None

def _optional_event(name):
    try:
        return getattr(_tl_events, name, None) if _tl_events is not None else None
    except Exception:
        return None

RoomEvent = _optional_event("RoomEvent")
SystemEvent = _optional_event("SystemEvent")
NoticeEvent = _optional_event("NoticeEvent")
RoomNotifyEvent = _optional_event("RoomNotifyEvent")
InRoomBannerEvent = _optional_event("InRoomBannerEvent")
BottomEvent = _optional_event("BottomEvent")
ToastEvent = _optional_event("ToastEvent")
PerceptionEvent = _optional_event("PerceptionEvent")
GuideEvent = _optional_event("GuideEvent")
EnvelopePortalEvent = _optional_event("EnvelopePortalEvent")

try:
    from google.protobuf.message import Message as ProtoMessage
    from google.protobuf.json_format import MessageToDict
except Exception:
    ProtoMessage = ()
    MessageToDict = None

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
except Exception:
    Workbook = None

VERSION = "3.25.2"

def shadow_quiet_mode():
    """Evidence-only shadow workers must never let terminal encoding/UI affect capture."""
    return str(os.environ.get("TLC_SHADOW_QUIET") or os.environ.get("TLC_SHADOW_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}
SCHEMA_VERSION = "4.0"

# v2.17.0: self-contained analytical JSONL + human CSV; selective compressed RAW diagnostics; strict gift-JA learning.
JP_TEXT_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
JAPANESE_HTTP_HEADERS = {
    "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.7,en;q=0.6",
}
JAPANESE_HTTP_PARAMS = {
    "app_language": "ja",
    "browser_language": "ja-JP",
    "webcast_language": "ja",
    "tz_name": "Asia/Tokyo",
    "priority_region": "JP",
    "region": "JP",
}
JAPANESE_WS_PARAMS = {
    "app_language": "ja",
    "browser_language": "ja-JP",
    "webcast_language": "ja",
    "tz_name": "Asia/Tokyo",
}

# v2.17.0 storage policy. Daily collection stores self-contained analytical data.
# Set TLC_RAW_MODE=full before launch only when protocol-level diagnostics are required.
RAW_MODE = str(os.environ.get("TLC_RAW_MODE", "selective") or "selective").strip().lower()
if RAW_MODE not in {"selective", "full", "off"}:
    RAW_MODE = "selective"
RAW_DIAGNOSTIC_MAX_BYTES = 16 * 1024 * 1024
TREASURE_WIRE_WATCH_MAX_BYTES = 32 * 1024 * 1024
WIRE_MESSAGE_CAPTURE_MAX_BYTES = 96 * 1024 * 1024
WEBSOCKET_MESSAGE_CAPTURE_MAX_BYTES = 64 * 1024 * 1024
PORTAL_WIRE_RING_SECONDS = 900.0
PORTAL_WIRE_RING_MAX_BYTES = 48 * 1024 * 1024
PORTAL_WIRE_RING_MAX_MESSAGES = 16000
RAW_FIRST_BY_KIND = {"gift_event": 5, "envelope": 20, "treasure_box": 20, "tt_system": 100, "portal_result": 100}
RAW_EVERY_BY_KIND = {"gift_event": 500, "envelope": 200, "treasure_box": 200, "tt_system": 1, "portal_result": 1}
RAW_FIRST_DEFAULT = 1
RAW_EVERY_DEFAULT = 5000

GIFT_JA_REJECT_EXACT = {
    "初めてのギフター", "ハイレベルなメンバー",
}
GIFT_JA_REJECT_PARTS = (
    "ファンクラブ歴", "ファンクラブメンバー", "ギフター", "メンバー",
    "フォローしました", "フォロワー", "コメント", "視聴者", "配信者",
)

# ---------- terminal color helpers ----------
ANSI_RESET   = "\033[0m"
ANSI_BOLD    = "\033[1m"
ANSI_DIM     = "\033[2m"
ANSI_GREEN   = "\033[92m"
ANSI_CYAN    = "\033[96m"
ANSI_BLUE    = "\033[94m"
ANSI_MAGENTA = "\033[95m"
ANSI_YELLOW  = "\033[93m"
ANSI_RED     = "\033[91m"
ANSI_WHITE   = "\033[97m"
ANSI_GRAY    = "\033[90m"

def enable_windows_vt():
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        pass
    return False

VT_ENABLED = enable_windows_vt()

def color(text, code):
    """Display styling must never be able to break collection."""
    try:
        text = str(text)
        return f"{code}{text}{ANSI_RESET}" if VT_ENABLED else text
    except Exception:
        return str(text)

def strip_ansi(text):
    try:
        return re.sub(r"\x1b\[[0-9;]*m", "", str(text))
    except Exception:
        return str(text)

if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("TLC_CONFIG_ROOT") or (BASE / "config"))
LOGS = BASE / "logs"
INTERNAL_DATA = BASE / "data"
# Optional shared data folder used by older local installations. Do not create
# it automatically: presence alone opts in; otherwise keep the portable default.
PREFERRED_DATA_ROOT = Path(r"C:\TikTokLiveSettingFile\TikTokLiveCollector\data")

def default_data_root(preferred=None):
    candidate = Path(preferred) if preferred is not None else PREFERRED_DATA_ROOT
    try:
        if candidate.is_dir():
            return candidate.resolve()
    except OSError:
        pass
    return INTERNAL_DATA.resolve()

LOCAL_STORAGE_CONFIG = CONFIG / "storage.json"
# Fully portable: user-owned settings belong inside this extracted program.
# Historical external roots can still be selected from the GUI explicitly.
SHARED_STORAGE_CONFIG = CONFIG / "storage.shared.json"
PARSER_ERROR_LOG = LOGS / "parser_errors.log"
for p in (CONFIG, LOGS, INTERNAL_DATA):
    p.mkdir(parents=True, exist_ok=True)

def atomic_json_write(path: Path, payload, retries=6):
    """Crash-tolerant same-directory JSON replacement for small critical settings files.

    The temporary file lives beside the destination so os.replace() stays on the same
    filesystem.  Short retries cover transient Windows antivirus/indexer sharing races.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    last_error = None
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        for i in range(max(1, int(retries))):
            try:
                os.replace(tmp, path)
                return
            except Exception as e:
                last_error = e
                if i + 1 < retries:
                    time.sleep(0.04 * (i + 1))
        raise last_error or OSError("atomic replace failed")
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass

def _read_storage_path(path):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        raw = str(obj.get("data_root") or "").strip() if isinstance(obj, dict) else ""
        if raw == "__DEFAULT__":
            return default_data_root()
        if raw:
            return Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
    except Exception:
        pass
    return None

def resolve_data_root():
    env = str(os.environ.get("TLC_DATA_ROOT") or "").strip()
    if env:
        return Path(os.path.expandvars(os.path.expanduser(env))).resolve()
    # Shared setting wins so a later change made in any version takes effect for all
    # versions under the same parent on their next launch.
    p = _read_storage_path(SHARED_STORAGE_CONFIG)
    if p is not None:
        return p
    # Local setting is a fallback if the shared parent was not writable.
    p = _read_storage_path(LOCAL_STORAGE_CONFIG)
    if p is not None:
        return p
    return default_data_root()

DATA = resolve_data_root()
DATA.mkdir(parents=True, exist_ok=True)

def storage_settings_snapshot():
    return {
        "data_root": str(DATA),
        "internal_default": str(default_data_root()),
        "portable_default": str(INTERNAL_DATA.resolve()),
        "is_default": DATA.resolve() == default_data_root(),
        "local_settings": str(LOCAL_STORAGE_CONFIG),
        "shared_settings": str(SHARED_STORAGE_CONFIG),
    }

def set_data_root(path_text=None, use_default=False):
    """Change the root used for *future* sessions and persist it.

    Prefer the user's existing standard data folder; otherwise BASE/data.
    The shared marker lets later Collector versions under the same parent inherit the choice.
    """
    global DATA
    if use_default:
        new_root = default_data_root()
        stored_value = "__DEFAULT__"
    else:
        raw = str(path_text or "").strip()
        if not raw:
            raise ValueError("data_root is empty")
        new_root = Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
        stored_value = str(new_root)
    if new_root.exists() and not new_root.is_dir():
        raise ValueError("data_root points to a file")
    new_root.mkdir(parents=True, exist_ok=True)
    probe = new_root / f".tlc_write_test_{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except Exception as e:
        raise ValueError(f"data_root is not writable: {e}")

    payload = {"data_root": stored_value, "updated_at": now_iso() if 'now_iso' in globals() else datetime.now().astimezone().isoformat()}
    CONFIG.mkdir(parents=True, exist_ok=True)
    atomic_json_write(LOCAL_STORAGE_CONFIG, payload)
    shared_ok = True
    shared_error = ""
    try:
        atomic_json_write(SHARED_STORAGE_CONFIG, payload)
    except Exception as e:
        shared_ok = False
        shared_error = repr(e)
    DATA = new_root
    out = storage_settings_snapshot()
    out.update({"shared_persisted": shared_ok, "shared_error": shared_error})
    return out

UI_CONFIG = CONFIG / "ui.json"
CONNECTION_ERROR_LOG = LOGS / "connection_errors.log"
STARTUP_ERROR_LOG = LOGS / "startup_errors.log"

CURRENT_LANG = "zh"

UI_TEXT = {
    "zh": {
        "subtitle": "独立采集 / 自动重连 / 多语言界面 / 紧凑存储",
        "target_prompt": "输入 TikTok LIVE URL 或 @用户名（L=切换语言）: ",
        "language_title": "选择界面语言（仅改变显示，不改变采集数据）",
        "language_zh": "中文",
        "language_ja": "日本語",
        "language_invalid": "无效的语言编号。",
        "language_changed": "界面语言已切换为中文。",
        "language_changed_ja": "界面语言已切换为日语。",
        "no_target": "未输入直播间。",
        "mode_default": "默认",
        "mode_comment": "评论",
        "mode_gift": "礼物",
        "mode_join": "入场",
        "mode_like": "点赞",
        "mode_share_follow": "分享/关注",
        "mode_system": "系统",
        "menu": "[0 默认] [1 评论] [2 礼物] [3 入场] [4 点赞] [5 分享/关注] [6 系统] [H 帮助] [Ctrl+C 停止]",
        "menu_desc": "切换会清屏并重放本次直播历史；只改变显示，不影响后台持续采集。",
        "stopping": "正在停止并保存...",
        "connection_failed": "连接失败",
        "reason": "原因",
        "reason_offline": "该主播当前未开播。",
        "reason_http400": "连接握手失败（HTTP 400）；正在自动尝试兼容连接。",
        "reason_timeout": "连接 TikTok 超时。",
        "reason_network": "网络连接失败。",
        "reason_unknown": "连接发生未知错误。",
        "failure_menu": "[1] 重新连接  [2] 更改直播间  [3] 退出",
        "failure_choice": "请选择: ",
        "retrying": "重新连接...",
        "change_target": "返回直播间输入。",
        "exit": "退出。",
        "data_saved": "数据已保存",
        "press_enter_exit": "按 Enter 退出...",
        "parser_error": "解析异常",
        "parser_logged": "已跳过并记录到 logs\\parser_errors.log",
        "unrecognized_emote": "［表情包无法识别］",
        "emote_identified": "（表情包无法显示，识别为：{labels}）",
        "gift_image_available": "🖼",
        "gift_image_missing": "🎁",
        "header_room": "直播间",
        "header_run": "运行",
        "header_comment": "评论",
        "header_gift": "礼物",
        "header_join": "入场",
        "header_like": "点赞",
        "header_share": "分享",
        "header_follow": "关注",
        "col_time": "时间",
        "col_user": "用户名",
        "col_content": "内容",
        "col_gift": "礼物名称",
        "col_qty": "数量",
        "col_unit": "单价(钻石)",
        "col_total": "总价值(钻石)",
        "col_sender": "赠送用户",
        "reconnect_wait": "TikTok 暂时拒绝 WebSocket (HTTP 400)，{delay} 秒后自动重试…",
    },
    "ja": {
        "subtitle": "独立収集 / 自動再接続 / 多言語UI / RAW完全保存",
        "target_prompt": "TikTok LIVE URL または @ユーザー名を入力（L=言語切替）: ",
        "language_title": "表示言語を選択（表示のみ変更・収集データは不変）",
        "language_zh": "中文",
        "language_ja": "日本語",
        "language_invalid": "無効な言語番号です。",
        "language_changed": "表示言語を中国語に切り替えました。",
        "language_changed_ja": "表示言語を日本語に切り替えました。",
        "no_target": "LIVEが入力されていません。",
        "mode_default": "デフォルト",
        "mode_comment": "コメント",
        "mode_gift": "ギフト",
        "mode_join": "入室",
        "mode_like": "いいね",
        "mode_share_follow": "シェア/フォロー",
        "mode_system": "システム",
        "menu": "[0 デフォルト] [1 コメント] [2 ギフト] [3 入室] [4 いいね] [5 シェア/フォロー] [6 システム] [H ヘルプ] [Ctrl+C 停止]",
        "menu_desc": "切替時に画面を消去して今回のLIVE履歴を再表示します。表示だけが変わり、収集データには影響しません。",
        "stopping": "停止して保存しています...",
        "connection_failed": "接続失敗",
        "reason": "原因",
        "reason_offline": "このユーザーは現在LIVE配信していません。",
        "reason_http400": "TikTok が WebSocket 接続を拒否しました（HTTP 400）。",
        "reason_timeout": "TikTok への接続がタイムアウトしました。",
        "reason_network": "ネットワーク接続に失敗しました。",
        "reason_unknown": "接続中に不明なエラーが発生しました。",
        "failure_menu": "[1] 再接続  [2] LIVE名を変更  [3] 終了",
        "failure_choice": "選択してください: ",
        "retrying": "再接続します...",
        "change_target": "LIVE入力に戻ります。",
        "exit": "終了します。",
        "data_saved": "データ保存先",
        "press_enter_exit": "Enterで終了...",
        "parser_error": "解析エラー",
        "parser_logged": "スキップして logs\\parser_errors.log に記録しました",
        "unrecognized_emote": "［スタンプを認識できません］",
        "emote_identified": "（スタンプ画像は表示できません。識別：{labels}）",
        "gift_image_available": "🖼",
        "gift_image_missing": "🎁",
        "header_room": "LIVE",
        "header_run": "稼働",
        "header_comment": "コメント",
        "header_gift": "ギフト",
        "header_join": "入室",
        "header_like": "いいね",
        "header_share": "シェア",
        "header_follow": "フォロー",
        "col_time": "時刻",
        "col_user": "ユーザー名",
        "col_content": "内容",
        "col_gift": "ギフト名",
        "col_qty": "数量",
        "col_unit": "単価(ダイヤ)",
        "col_total": "合計(ダイヤ)",
        "col_sender": "送信ユーザー",
        "reconnect_wait": "TikTok が WebSocket 接続を一時拒否しました (HTTP 400)。{delay} 秒後に再試行します…",
    },
}

def tr(key):
    return UI_TEXT.get(CURRENT_LANG, UI_TEXT["zh"]).get(key, key)

def render_comment_message(st):
    """UI-only rendering. Stored data never depends on UI language."""
    if not isinstance(st, dict):
        return ""

    original = st.get("message") or st.get("original_message") or ""
    visible = str(original).replace("\ufffc", "").replace("\ufffd", "").strip()
    emotes = st.get("emotes") or []

    if emotes:
        labels = []
        for e in emotes:
            if not isinstance(e, dict):
                continue
            label = e.get("name") or e.get("display_name")
            if not label and e.get("emote_id"):
                label = f"EMOTE_ID={e.get('emote_id')}"
            if not label and e.get("id"):
                label = f"EMOTE_ID={e.get('id')}"
            if label:
                labels.append(str(label))
        if not labels:
            labels = ["ID/名称未提供" if CURRENT_LANG == "zh" else "ID/名称なし"]
        suffix = tr("emote_identified").format(labels="、".join(labels))
        return f"{visible} {suffix}".strip()

    if st.get("content_kind") == "unrecognized_emote" or st.get("unrecognized_emote"):
        return visible if visible else tr("unrecognized_emote")
    return original

def load_ui_language():
    global CURRENT_LANG
    try:
        if UI_CONFIG.exists():
            obj = json.loads(UI_CONFIG.read_text(encoding="utf-8"))
            lang = obj.get("language")
            if lang in ("zh", "ja"):
                CURRENT_LANG = lang
    except Exception:
        pass

def save_ui_language():
    try:
        atomic_json_write(UI_CONFIG, {"language": CURRENT_LANG})
    except Exception:
        pass

def choose_language():
    global CURRENT_LANG
    while True:
        print()
        print("=" * 44)
        print(tr("language_title"))
        print("=" * 44)
        print("0  中文")
        print("1  日本語")
        print()
        choice = input("> ").strip()
        if choice == "0":
            CURRENT_LANG = "zh"
            save_ui_language()
            print(tr("language_changed"))
            return
        if choice == "1":
            CURRENT_LANG = "ja"
            save_ui_language()
            print(tr("language_changed_ja"))
            return
        print(tr("language_invalid"))

load_ui_language()

def now_dt():
    return datetime.now().astimezone()

def now_iso():
    return now_dt().isoformat(timespec="milliseconds")

def safe_get(obj, *names, default=None):
    for n in names:
        try:
            v = getattr(obj, n)
            if v is not None:
                return v
        except Exception:
            pass
    return default

def primitive(obj: Any, depth=0):
    if depth > 10:
        return repr(obj)
    if isinstance(obj, int) and not isinstance(obj, bool) and abs(obj)>9007199254740991:
        return str(obj)
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, bytes):
        return {"encoding": "hex", "data": obj.hex()}
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (list, tuple, set)):
        return [primitive(x, depth+1) for x in obj]
    if isinstance(obj, dict):
        return {str(k): primitive(v, depth+1) for k, v in obj.items()}
    if ProtoMessage and isinstance(obj, ProtoMessage):
        try:
            return MessageToDict(
                obj,
                preserving_proto_field_name=True,
                use_integers_for_enums=False,
            )
        except Exception:
            return repr(obj)
    if is_dataclass(obj):
        try:
            return primitive(asdict(obj), depth+1)
        except Exception:
            pass
    for meth in ("model_dump", "dict", "to_dict"):
        fn = getattr(obj, meth, None)
        if callable(fn):
            try:
                return primitive(fn(), depth+1)
            except Exception:
                pass
    d = getattr(obj, "__dict__", None)
    if isinstance(d, dict):
        return {
            str(k): primitive(v, depth+1)
            for k, v in d.items()
            if not str(k).startswith("_")
        }
    return repr(obj)

TREASURE_HINT_TOKENS = (
    "diamond", "coin", "amount", "price", "value", "people", "person", "user_count",
    "envelope", "treasure", "lucky", "box", "portal", "traffic", "reward", "unpack",
    "business", "skin", "send_user", "sender", "display", "room_id"
)

def protocol_field_hints(obj, max_items=240, max_nodes=6000):
    """Return a bounded, JSON-safe map of protocol fields useful for future box decoding.

    This intentionally does not guess semantics.  It records paths whose field names look
    related to price/people/envelope/traffic so a later protocol change can be diagnosed
    without retaining a second full copy of every event.
    """
    try:
        root = primitive(obj)
    except Exception:
        return {}
    out = {}
    stack = [("$", root)]
    seen = 0
    while stack and len(out) < max_items and seen < max_nodes:
        path, cur = stack.pop()
        seen += 1
        if isinstance(cur, dict):
            for k, v in cur.items():
                kp = f"{path}.{k}"
                low = str(k).lower()
                if any(tok in low for tok in TREASURE_HINT_TOKENS):
                    if isinstance(v, (str, int, float, bool)) or v is None:
                        vv = str(v) if isinstance(v, int) and not isinstance(v, bool) and (low.endswith("id") or abs(v)>9007199254740991) else v
                        if isinstance(vv, str) and len(vv) > 240:
                            vv = vv[:240] + "…"
                        out[kp] = vv
                    elif isinstance(v, (list, dict)):
                        try:
                            text = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
                            out[kp] = text[:480] + ("…" if len(text) > 480 else "")
                        except Exception:
                            pass
                if isinstance(v, (dict, list)):
                    stack.append((kp, v))
        elif isinstance(cur, list):
            # Limit fan-out from large websocket batches while still seeing representative fields.
            for i, v in enumerate(cur[:160]):
                if isinstance(v, (dict, list)):
                    stack.append((f"{path}[{i}]", v))
    return out


def protocol_methods(obj, max_items=80):
    """Collect method/message type names from nested protocol wrappers, bounded and deduped."""
    try:
        root = primitive(obj)
    except Exception:
        return []
    found, seen_values = [], set()
    stack = [root]
    nodes = 0
    while stack and len(found) < max_items and nodes < 6000:
        cur = stack.pop(); nodes += 1
        if isinstance(cur, dict):
            for k, v in cur.items():
                low = str(k).lower()
                if low in {"method", "message_type", "msg_type", "event_type", "type_name", "event_name"} and isinstance(v, (str,int)):
                    text = str(v)
                    if text and text not in seen_values:
                        seen_values.add(text); found.append(text)
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for v in cur[:160]:
                if isinstance(v, (dict, list)):
                    stack.append(v)
    return found

def normalize_target(s: str) -> str:
    s = s.strip()
    if "tiktok.com/" in s:
        s = s.split("tiktok.com/", 1)[1].split("/", 1)[0]
    if not s.startswith("@"):
        s = "@" + s
    return s

async def probe_live_room(target: str) -> dict:
    """Lightweight HTTP-only LIVE probe used by WAITING_NEXT_LIVE.

    It intentionally does not open a WebSocket, start capture, create a session
    directory, or launch optional workers.  The watcher only needs to know whether
    the target is live and which room_id is current.
    """
    target = normalize_target(target)
    client = TikTokLiveClient(unique_id=target)
    try:
        try:
            unique_id = await client._resolve_user_id(client._unique_id)
        except Exception:
            unique_id = target.lstrip("@")
        try:
            room_id = int(await client.web.fetch_room_id_from_html(unique_id))
        except Exception as first:
            text = (type(first).__name__ + " " + str(first)).lower()
            if "useroffline" in text or "is offline" in text:
                return {"live": False, "room_id": None, "reason": "offline"}
            try:
                room_id = int(await client.web.fetch_room_id_from_api(unique_id))
            except Exception as second:
                text2 = (type(second).__name__ + " " + str(second)).lower()
                if "useroffline" in text2 or "is offline" in text2:
                    return {"live": False, "room_id": None, "reason": "offline"}
                raise
        alive = bool(await client.web.fetch_is_live(room_id=room_id))
        return {"live": alive, "room_id": str(room_id), "reason": "live" if alive else "offline"}
    finally:
        # TikTokLive 6.6.6 exposes a public client.close() that closes the HTTP
        # client and cleans its tasks.  No WebSocket was opened by this probe.
        close = getattr(client, "close", None) or getattr(client.web, "close", None)
        try:
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await asyncio.wait_for(result, timeout=5)
        except Exception:
            pass

def common_obj(event):
    return safe_get(event, "common")

def msg_id_of(event):
    common = common_obj(event)
    mid = safe_get(common, "msg_id")
    if mid is None:
        mid = safe_get(event, "msg_id")
    return str(mid) if mid not in (None, "", 0) else None

def create_time_of(event):
    common = common_obj(event)
    return safe_get(common, "create_time", default=None)

def room_id_of(event):
    common = common_obj(event)
    rid = safe_get(common, "room_id", default=None)
    return str(rid) if rid not in (None, "", 0) else None

def extract_badges(user):
    out = []
    raw_list = safe_get(user, "badge_list", default=[]) or []
    for b in raw_list:
        try:
            combine = safe_get(b, "combine")
            text = safe_get(combine, "str") if combine else None
            level = None
            ple = safe_get(b, "privilege_log_extra")
            if ple:
                level = safe_get(ple, "level")
            if text or level:
                out.append({
                    "text": text,
                    "level": int(level) if str(level).isdigit() else level,
                    "display_type": safe_get(b, "display_type"),
                    "scene_type": safe_get(b, "scene_type"),
                    "priority_type": safe_get(b, "priority_type"),
                })
        except Exception:
            pass
    return out

def infer_levels(user):
    badges = extract_badges(user)
    user_level = None
    fan_club_name = None
    fan_club_level = None

    for b in badges:
        txt = b.get("text")
        lvl = b.get("level")
        if txt and txt != "ルミナー" and str(txt).isdigit():
            user_level = int(txt)
        elif txt == "ルミナー":
            fan_club_name = txt
            fan_club_level = lvl

    return user_level, fan_club_name, fan_club_level, badges

def first_image_url(obj):
    """
    Best-effort extraction of a TikTok Image-like object without assuming one proto version.
    Keeps image metadata for JSON/AI/export even though CMD cannot render bitmap cells.
    """
    if obj is None:
        return None
    candidates = []
    for name in ("url_list", "urls", "url", "uri"):
        v = safe_get(obj, name)
        if isinstance(v, (list, tuple)):
            candidates.extend([str(x) for x in v if x])
        elif v:
            candidates.append(str(v))
    # Sometimes image data is nested one level deeper.
    for name in ("image", "icon", "thumbnail"):
        nested = safe_get(obj, name)
        if nested is not None and nested is not obj:
            u = first_image_url(nested)
            if u:
                candidates.append(u)
    return candidates[0] if candidates else None

def gift_image_info(gift):
    if gift is None:
        return {
            "icon_url": None,
            "image_url": None,
        }
    icon_obj = safe_get(gift, "icon")
    image_obj = safe_get(gift, "image")
    if image_obj is None:
        image_obj = safe_get(gift, "gift_image")
    return {
        "icon_url": first_image_url(icon_obj),
        "image_url": first_image_url(image_obj),
    }

def all_image_urls(obj, depth=0, seen=None):
    """Collect every HTTP(S) image URL exposed by a TikTok image/emote object."""
    if obj is None or depth > 6:
        return []
    if seen is None:
        seen = set()
    oid = id(obj)
    if oid in seen:
        return []
    seen.add(oid)
    out = []
    if isinstance(obj, str):
        return [obj] if obj.startswith(("http://", "https://")) else []
    if isinstance(obj, (list, tuple, set)):
        for x in obj:
            out.extend(all_image_urls(x, depth+1, seen))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in {"url", "urls", "url_list", "uri", "image", "icon", "thumbnail", "image_url", "icon_url"}:
                out.extend(all_image_urls(v, depth+1, seen))
    else:
        for name in ("url_list", "urls", "url", "uri", "image", "icon", "thumbnail", "image_url", "icon_url"):
            try:
                v = getattr(obj, name)
            except Exception:
                continue
            out.extend(all_image_urls(v, depth+1, seen))
    result, used = [], set()
    for u in out:
        if u and u not in used:
            used.add(u); result.append(u)
    return result

def _dict_pick(d, *keys, default=None):
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def _contains_japanese(value):
    return isinstance(value, str) and bool(JP_TEXT_RE.search(value))


def _find_japanese_catalog_name(obj, depth=0):
    """Find a Japanese-looking *name-like* string without treating arbitrary JP text as a gift name."""
    if obj is None or depth > 8:
        return None
    if isinstance(obj, dict):
        preferred = []
        secondary = []
        for k, v in obj.items():
            key = str(k).lower()
            # Color/appearance metadata can contain Japanese labels such as
            # "スカイブルー"; those are not gift names.
            if any(token in key for token in ("color", "colour", "avg_color", "color_info")):
                continue
            if any(token in key for token in ("name", "title", "display", "local", "i18n", "ja", "jp")):
                preferred.append(v)
            elif depth < 5:
                secondary.append(v)
        for v in preferred:
            if _contains_japanese(v):
                s = str(v).strip()
                if 0 < len(s) <= 160 and not s.startswith(("http://", "https://")):
                    return s
            found = _find_japanese_catalog_name(v, depth + 1)
            if found:
                return found
        # Only recurse into non-name fields after name-like fields have been exhausted.
        for v in secondary:
            if isinstance(v, (dict, list, tuple)):
                found = _find_japanese_catalog_name(v, depth + 1)
                if found:
                    return found
        return None
    if isinstance(obj, (list, tuple)):
        for v in obj:
            found = _find_japanese_catalog_name(v, depth + 1)
            if found:
                return found
    return None


def _gift_catalog_candidate(node):
    """Return a conservative gift ID for a catalog gift row, otherwise None."""
    if not isinstance(node, dict):
        return None
    gid = _dict_pick(node, "gift_id", "giftId", "id", "gift_id_str")
    if gid in (None, "", 0, "0"):
        return None
    name = _dict_pick(node, "name", "gift_name")
    has_gift_shape = any(
        k in node for k in (
            "diamond_count", "diamond", "diamonds", "gift_type", "type",
            "image", "icon", "gift_image", "combo", "is_combo", "describe"
        )
    )
    # Avoid indexing arbitrary nested image/badge IDs. A gift entry normally has a name
    # and at least one gift-shaped metadata field.
    if not isinstance(name, str) or not name.strip() or not has_gift_shape:
        return None
    return str(gid)


def build_gift_catalog_index(raw_catalog):
    """Build a loss-minimising gift_id -> metadata index from TikTok's gift list response."""
    out = {}

    def visit(obj, path="$", depth=0):
        if depth > 12:
            return
        if isinstance(obj, dict):
            gid = _gift_catalog_candidate(obj)
            if gid:
                default_name = _dict_pick(obj, "name", "gift_name", "display_name", "title")
                jp_name = default_name.strip() if _contains_japanese(default_name) else _find_japanese_catalog_name(obj)
                urls = all_image_urls(obj)
                entry = {
                    "gift_id": gid,
                    "catalog_name": str(default_name).strip() if default_name not in (None, "") else None,
                    "name_ja": jp_name,
                    "diamond_count": _dict_pick(obj, "diamond_count", "diamond", "diamonds"),
                    "image_url": urls[0] if urls else None,
                    "image_urls": urls,
                    "catalog_path": path,
                    "raw_catalog_gift": obj,
                }
                old = out.get(gid)
                # Prefer candidates with Japanese text, then price/image richness.
                def score(x):
                    return (
                        4 if x.get("name_ja") else 0,
                        2 if x.get("diamond_count") not in (None, "") else 0,
                        1 if x.get("image_url") else 0,
                    )
                if old is None or score(entry) > score(old):
                    out[gid] = entry
            for k, v in obj.items():
                if isinstance(v, (dict, list, tuple)):
                    visit(v, f"{path}.{k}", depth + 1)
        elif isinstance(obj, (list, tuple)):
            for i, v in enumerate(obj):
                if isinstance(v, (dict, list, tuple)):
                    visit(v, f"{path}[{i}]", depth + 1)

    visit(raw_catalog)
    return out



GIFT_JA_SEND_PATTERNS = (
    re.compile(r"(?P<name>[^\n\r]{1,100}?)を送信しました"),
    re.compile(r"(?P<name>[^\n\r]{1,100}?)を送りました"),
    re.compile(r"(?P<name>[^\n\r]{1,100}?)を贈りました"),
    re.compile(r"(?P<name>[^\n\r]{1,100}?)を送信"),
)


def _clean_japanese_gift_candidate(text, user_nickname=None):
    if not isinstance(text, str):
        return None
    # Never extract a gift label from unresolved display templates.
    if re.search(r"[{}]|\ufffd", text):
        return None
    x = text.strip().strip('「」『』【】[]()（）')
    if not x or not _contains_japanese(x) or x.startswith(('http://','https://')):
        return None
    # Full official feed strings often look like "USER: ギフトを送信しました".
    # Keep the portion closest to the send verb, stripping the sender prefix.
    for pat in GIFT_JA_SEND_PATTERNS:
        m = pat.search(x)
        if m:
            x = m.group('name').strip()
            if user_nickname:
                x = x.replace(str(user_nickname), '', 1).strip(' ：:・-—さんが')
            # If a sender prefix remains, the final clause after a colon / Japanese が is the gift.
            for sep in ('：', ':'):
                if sep in x:
                    x = x.rsplit(sep, 1)[-1].strip()
            if 'が' in x and len(x.rsplit('が',1)[-1].strip()) >= 1:
                tail=x.rsplit('が',1)[-1].strip()
                if len(tail) <= 80:
                    x=tail
            x = re.sub(r'^[\s・:：\-—]+|[\s・:：\-—]+$', '', x)
            break
    # Reject UI sentences and likely user/comment strings.
    if any(token in x for token in ('送信しました','送りました','贈りました','フォロー','コメント','ライブ配信')):
        return None
    if x in GIFT_JA_REJECT_EXACT or any(token in x for token in GIFT_JA_REJECT_PARTS):
        return None
    if len(x) > 80 or len(x) < 1:
        return None
    return x


def extract_japanese_gift_name_from_event(event, gift_id=None, user_nickname=None):
    """Extract a localized gift label only from structurally safe GiftEvent fields.

    v2.18.3 proved that scanning arbitrary descendants of ``gift`` is unsafe:
    ``gift.color_infos[0].color_name`` can be Japanese while describing a color,
    not the gift. Therefore this function uses a whitelist:
      1) direct gift-name fields; or
      2) official display/tray text that explicitly says a gift was sent.
    """
    raw = primitive(event)
    wanted = str(gift_id or '')
    candidates = []
    seen = set()

    unsafe_path_tokens = (
        'color_info', 'color_name', 'avg_color', 'color_values', '.color.',
        'nickname', 'bio', 'signature', 'comment', 'display_id', 'unique_id',
        'user_value.user', 'badge', 'creator_success_info', 'fan_club', 'fans_club',
    )
    direct_suffixes = (
        '.gift.name', '.gift.gift_name', '.gift.display_name',
        '.gift.localized_name', '.gift.name_ja', '.gift.ja_name', '.gift.title',
    )
    display_tokens = (
        'display_text_for_audience', 'display_text_for_sender',
        'display_text_for_anchor', 'tray_display_text', 'display_text',
        'gift_value',
    )

    def add(value, path, score):
        if not isinstance(value, str):
            return
        value = value.strip()
        if not value or not _contains_japanese(value):
            return
        p = path.lower()
        if any(tok in p for tok in unsafe_path_tokens):
            return

        explicit_send = any(pat.search(value) for pat in GIFT_JA_SEND_PATTERNS)
        direct_name = any(p.endswith(suf) for suf in direct_suffixes)
        official_display_send = explicit_send and any(tok in p for tok in display_tokens)
        if not direct_name and not official_display_send:
            return

        cand = _clean_japanese_gift_candidate(value, user_nickname=user_nickname)
        if not cand:
            return
        if cand in GIFT_JA_REJECT_EXACT or any(token in cand for token in GIFT_JA_REJECT_PARTS):
            return
        key = (cand, path)
        if key in seen:
            return
        seen.add(key)

        if direct_name:
            score += 220
        if official_display_send:
            score += 180
        if 'display_text_for_audience' in p:
            score += 30
        elif 'display_text_for_sender' in p:
            score += 25
        elif 'display_text_for_anchor' in p:
            score += 20
        elif 'tray_display_text' in p:
            score += 15
        score += max(0, 20 - len(cand) // 3)
        candidates.append((score, cand, path, value))

    def visit(obj, path='$', depth=0):
        if obj is None or depth > 14:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kp = f'{path}.{k}'
                if isinstance(v, str):
                    add(v, kp, 0)
                elif isinstance(v, (dict, list, tuple)):
                    visit(v, kp, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for i, v in enumerate(obj):
                visit(v, f'{path}[{i}]', depth + 1)

    visit(raw)
    if not candidates:
        return {
            'gift_id': wanted or None, 'name_ja': None,
            'source_path': None, 'source_text': None, 'score': 0,
        }
    candidates.sort(key=lambda x: (x[0], -len(x[1])), reverse=True)
    score, cand, path, source_text = candidates[0]
    return {
        'gift_id': wanted or None, 'name_ja': cand,
        'source_path': path, 'source_text': source_text, 'score': score,
    }


def _load_ja_alias_file(path):
    try:
        d=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return {
            'by_gift_id': d.get('by_gift_id') or {},
            'by_english_name': d.get('by_english_name') or {},
            'details_by_gift_id': d.get('details_by_gift_id') or {},
        }
    except Exception:
        return {'by_gift_id': {}, 'by_english_name': {}, 'details_by_gift_id': {}}


def _merge_ja_alias_maps(*maps):
    out={'by_gift_id':{},'by_english_name':{}}
    for m in maps:
        if not isinstance(m,dict): continue
        out['by_gift_id'].update(m.get('by_gift_id') or {})
        out['by_english_name'].update(m.get('by_english_name') or {})
    return out

def _load_ja_catalog_details(path):
    try:
        d=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        raw=d.get('details_by_gift_id') if isinstance(d,dict) else {}
        return {str(gid):dict(row) for gid,row in (raw or {}).items() if isinstance(row,dict)}
    except Exception:
        return {}


def _ja_catalog_row_rank(row):
    if not isinstance(row,dict) or not row.get('name_ja'):
        return 0
    src=(str(row.get('source') or '')+' '+str(row.get('source_url') or '')).lower()
    if 'manual' in src or 'override' in src: return 600
    if 'live studio' in src: return 550
    if 'region-ja' in src: return 450
    if 'bundled seed' in src or 'bundled' in src: return 400
    if 'detail-ja' in src: return 300
    if row.get('verified'): return 250
    return 150



def extract_gift_name_reference(event, gift_id=None):
    """Extract TikTok display_text gift name_ref (e.g. live_gift_7934) from a GiftEvent."""
    raw = primitive(event)
    wanted = str(gift_id or "")
    found = None

    def visit(obj, depth=0):
        nonlocal found
        if found is not None or obj is None or depth > 12:
            return
        if isinstance(obj, dict):
            gv = obj.get("gift_value")
            if isinstance(gv, dict):
                gid = str(_dict_pick(gv, "gift_id", "id", default="") or "")
                nr = gv.get("name_ref")
                if (not wanted or not gid or gid == wanted) and isinstance(nr, dict):
                    key = _dict_pick(nr, "key")
                    pattern = _dict_pick(nr, "default_pattern", "default_value", "value")
                    if key or pattern:
                        found = {
                            "gift_id": gid or wanted or None,
                            "localization_key": str(key) if key not in (None, "") else None,
                            "display_name": str(pattern).strip() if pattern not in (None, "") else None,
                        }
                        return
            for v in obj.values():
                if isinstance(v, (dict, list, tuple)):
                    visit(v, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                visit(v, depth + 1)

    visit(raw)
    return found or {"gift_id": wanted or None, "localization_key": None, "display_name": None}


def emote_info(obj):
    """Loss-minimising, version-tolerant extraction for EmoteModel / EmoteWithIndex."""
    if obj is None:
        return None
    inner = safe_get(obj, "emote", "emote_model", default=None) or obj
    eid = safe_get(inner, "emote_id", "id", default=None)
    name = safe_get(inner, "name", "emote_name", "display_name", "text", default=None)
    urls = all_image_urls(inner)
    return {
        "emote_id": str(eid) if eid not in (None, "", 0) else None,
        "name": str(name) if name not in (None, "") else None,
        "image_url": urls[0] if urls else None,
        "image_urls": urls,
    }

def extract_emotes(event):
    values = []
    for field in ("emotes", "emote_list"):
        raw = safe_get(event, field, default=None)
        if raw:
            if isinstance(raw, (list, tuple)):
                values.extend(raw)
            else:
                values.append(raw)
    out = []
    for x in values:
        info = emote_info(x)
        if info:
            out.append(info)
    return out

def user_info(user):
    if user is None:
        return None

    user_level, fan_club_name, fan_club_level, badges = infer_levels(user)

    follow_info = safe_get(user, "follow_info")
    identity = safe_get(user, "user_identity")
    avatar = safe_get(user, "avatar_thumb", "avatar_medium", "avatar_large",
                      "avatar_url", "avatarThumb", "avatarMedium", "avatarLarger", default=None)
    avatar_url = (all_image_urls(avatar) or [None])[0] if avatar is not None else None

    return {
        "user_id": str(safe_get(user, "id", "user_id", default="") or "") or None,
        "sec_uid": safe_get(user, "sec_uid"),
        "unique_id": safe_get(user, "unique_id"),
        "display_id": safe_get(user, "display_id"),
        "nickname": safe_get(user, "nickname"),
        "avatar_url": avatar_url,
        "verified": bool(safe_get(user, "verified", default=False)),
        "user_level": user_level,
        "fan_club_name": fan_club_name,
        "fan_club_level": fan_club_level,
        "badges": badges,
        "following_count": safe_get(follow_info, "following_count") if follow_info else None,
        "follower_count": safe_get(follow_info, "follower_count") if follow_info else None,
        "follows_anchor": safe_get(identity, "is_follower_of_anchor") if identity else None,
        "mutual_following": safe_get(identity, "is_mutual_following_with_anchor") if identity else None,
        "is_moderator": bool(
            safe_get(identity, "is_moderator_of_anchor", default=False)
            if identity else
            safe_get(user, "is_moderator", default=False)
        ),
        "is_subscriber": bool(
            safe_get(identity, "is_subscriber_of_anchor", default=False)
            if identity else
            safe_get(user, "is_subscriber", default=False)
        ),
        "is_gift_giver": safe_get(identity, "is_gift_giver_of_anchor") if identity else None,
    }


def envelope_sender_info(event):
    """Build a normal user-shaped record from EnvelopeEvent sender fields.

    EnvelopeEvent does not consistently expose ``event.user`` across protocol versions;
    TikTok puts the sender identity in ``envelope_info``. Keep the normal user keys so
    GUI/search/export code can treat treasure-box senders like other users.
    """
    direct = safe_get(event, "user")
    if direct is not None:
        info = user_info(direct)
        if info:
            return info

    env = safe_get(event, "envelope_info")
    uid = safe_get(env, "send_user_id", "sender_user_id", "user_id", default=None)
    name = safe_get(env, "send_user_name", "sender_user_name", "sender_name", "nickname", default=None)
    avatar_obj = safe_get(env, "send_user_avatar", "sender_avatar", default=None)
    avatar_urls = all_image_urls(avatar_obj) if avatar_obj is not None else []
    uid = str(uid) if uid not in (None, "", 0) else None
    name = str(name).strip() if name not in (None, "") else None
    if not uid and not name:
        return None
    return {
        "user_id": uid,
        "sec_uid": None,
        "unique_id": None,
        "display_id": None,
        "nickname": name or uid,
        "verified": False,
        "user_level": None,
        "fan_club_name": None,
        "fan_club_level": None,
        "badges": [],
        "following_count": None,
        "follower_count": None,
        "follows_anchor": None,
        "mutual_following": None,
        "is_moderator": False,
        "is_subscriber": False,
        "is_gift_giver": None,
        "avatar_url": avatar_urls[0] if avatar_urls else None,
    }


def envelope_info(event):
    """Extract analytical fields plus loss-minimizing protocol diagnostics from EnvelopeEvent.

    v2.20 deliberately records more than the UI currently displays.  The goal is to make the
    next unknown 1000-coin/popularity box diagnosable from saved data before any presentation
    logic is decided.
    """
    env = safe_get(event, "envelope_info")
    display = safe_get(event, "display")
    common = common_obj(event)

    def get(*names):
        return primitive(safe_get(env, *names, default=None))

    business_type = get("business_type", "biz_type")
    diamond_count = get("diamond_count", "diamonds", "coin_count", "coins", "amount")
    people_count = get("people_count", "user_count", "count", "person_count")
    try:
        biz_num = int(business_type) if business_type not in (None, "") else None
    except Exception:
        biz_num = None
    try:
        diamonds_num = int(diamond_count) if diamond_count not in (None, "") else None
    except Exception:
        diamonds_num = None
    try:
        people_num = int(people_count) if people_count not in (None, "") else None
    except Exception:
        people_num = None
    business_kind = (
        "portal" if biz_num == 4 else
        "super_fan_box" if biz_num == 19 else
        "user_diamond" if biz_num == 1 else
        "other"
    )
    # Stable public EnvelopeInfo schemas define field #5 as diamondCount and field #6
    # as peopleCount for the entire Envelope family. v3.10 incorrectly treated Portal
    # peopleCount as promotion coins and added it to the amount. v3.11 keeps amount and
    # recipient count orthogonal: no arithmetic inference is allowed.
    treasure_pool_coins = diamonds_num if diamonds_num is not None and diamonds_num > 0 else None
    total_spend_coins = treasure_pool_coins
    promotion_coins = None
    recipient_count = people_num
    legacy_compat = forensic_legacy_portal_compat(biz_num, treasure_pool_coins, people_num)

    return {
        "envelope_id": get("envelope_id", "id"),
        "business_type": business_type,
        "business_kind": business_kind,
        "envelope_idc": get("envelope_idc", "idc"),
        "diamond_count": diamond_count,
        "people_count": people_count,
        "total_spend_coins": total_spend_coins,
        "treasure_pool_coins": treasure_pool_coins,
        "protocol_amount_coins": treasure_pool_coins,
        "promotion_coins": promotion_coins,
        "recipient_count": recipient_count,
        **legacy_compat,
        "field_presence": {
            "business_type": business_type is not None,
            "diamond_count": diamond_count is not None,
            "people_count": people_count is not None,
        },
        "amount_observed": treasure_pool_coins is not None,
        "amount_source": "envelope_info.diamond_count" if treasure_pool_coins is not None else None,
        "unpack_at": get("unpack_at", "unpack_time", "open_at"),
        "create_at": get("create_at", "created_at", "create_time"),
        "sender_user_id": get("send_user_id", "sender_user_id", "user_id"),
        "sender_name": get("send_user_name", "sender_user_name", "sender_name", "nickname"),
        "room_id": get("room_id"),
        "skin_id": get("skin_id"),
        "follow_show_status": get("follow_show_status"),
        "display": primitive(display),
        "event_class": event.__class__.__name__,
        "common_method": primitive(safe_get(common, "method", default=None)) if common is not None else None,
        "envelope_info_raw": primitive(env),
        "display_raw": primitive(display),
        "protocol_methods": protocol_methods(event),
        "protocol_hints": protocol_field_hints(event),
    }


def _text_candidates_from_primitive(obj, limit=40):
    """Collect human-facing TikTok notice text, ranked above protocol identifiers.

    v2.21.0 could choose ``WebcastRoomMessage`` before the actual display_text
    default_pattern.  Keep all useful candidates for diagnostics but rank prose/localized
    text ahead of method names, localization keys, URLs, colours and opaque IDs.
    """
    scored = []
    seen = set()
    preferred = {
        "default_pattern": 120,
        "message": 115,
        "content": 110,
        "text": 108,
        "title": 106,
        "description": 104,
        "toast": 102,
        "tip": 100,
        "tips": 100,
        "notice": 98,
        "subtitle": 96,
    }

    def classify(text, key=""):
        t = str(text or "").strip()
        if not t or len(t) > 1600:
            return None
        if t.startswith(("http://", "https://", "aweme://", "sslocal://")):
            return None
        if re.fullmatch(r"#[0-9A-Fa-f]{3,8}", t):
            return None
        if re.fullmatch(r"[0-9A-Fa-f]{24,}", t) or re.fullmatch(r"\d{12,}", t):
            return None
        if re.fullmatch(r"Webcast[A-Za-z0-9_]+(?:Message|Method)", t):
            return (t, 5)
        if re.fullmatch(r"[A-Za-z0-9_]+Event", t):
            return (t, 4)
        if re.fullmatch(r"(?:pm|webcast|live)_[A-Za-z0-9_\-.]+", t, flags=re.I):
            return (t, 20)
        base = preferred.get(str(key).lower(), 60)
        # Natural sentence-like strings are much more likely to be visible notices.
        if re.search(r"[\s。！？.!?]", t) or re.search(r"[\u3040-\u30ff\u3400-\u9fff]", t):
            base += 20
        return (t, base)

    def add(v, key=""):
        if not isinstance(v, str):
            return
        item = classify(v, key)
        if item is None:
            return
        t, score = item
        if t in seen:
            return
        seen.add(t)
        scored.append((score, len(scored), t))

    def walk(x, depth=0, parent_key=""):
        if depth > 10 or len(scored) >= limit * 4:
            return
        if isinstance(x, dict):
            # Visit semantic text fields before generic traversal.
            for k, v in x.items():
                if str(k).lower() in preferred:
                    if isinstance(v, str):
                        # Some display_text values are themselves JSON strings.
                        vv = v.strip()
                        if vv.startswith(("{", "[")):
                            try:
                                walk(json.loads(vv), depth + 1, str(k))
                            except Exception:
                                add(v, str(k))
                        else:
                            add(v, str(k))
                    else:
                        walk(v, depth + 1, str(k))
            for k, v in x.items():
                if str(k).lower() in preferred:
                    continue
                if isinstance(v, (dict, list, tuple)):
                    walk(v, depth + 1, str(k))
                else:
                    add(v, str(k))
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v, depth + 1, parent_key)
        else:
            add(x, parent_key)

    walk(obj)
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [t for _, _, t in scored[:limit]]

def _looks_protocol_placeholder(text):
    t = str(text or "").strip()
    if not t:
        return True
    if re.fullmatch(r"Webcast[A-Za-z0-9_]+(?:Message|Method)", t):
        return True
    if re.fullmatch(r"[A-Za-z0-9_]+Event", t):
        return True
    return False


def _read_wire_varint(data, pos):
    value = 0
    shift = 0
    start = pos
    while pos < len(data) and shift <= 63:
        b = data[pos]
        pos += 1
        value |= (b & 0x7F) << shift
        if not (b & 0x80):
            return value, pos
        shift += 7
    raise ValueError(f"invalid varint at {start}")



def _wire_fields(data, max_fields=512):
    """Decode a protobuf message at the wire level without requiring TikTokLiveProto.

    This is intentionally tiny and schema-agnostic. It exists as an insurance layer for
    known TikTok methods whose generated protobuf model can temporarily lag the server.
    Supported wire types are the scalar/fixed/length-delimited forms used by LIVE messages.
    Malformed tails return the fields decoded up to that point rather than raising.
    """
    blob = bytes(data or b"")
    out = []
    pos = 0
    try:
        while pos < len(blob) and len(out) < max_fields:
            key, pos = _read_wire_varint(blob, pos)
            if key == 0:
                break
            field_no = key >> 3
            wire = key & 7
            if field_no <= 0:
                break
            if wire == 0:
                value, pos = _read_wire_varint(blob, pos)
            elif wire == 1:
                if pos + 8 > len(blob):
                    break
                value = blob[pos:pos + 8]
                pos += 8
            elif wire == 2:
                ln, pos = _read_wire_varint(blob, pos)
                if ln < 0 or pos + ln > len(blob):
                    break
                value = blob[pos:pos + ln]
                pos += ln
            elif wire == 5:
                if pos + 4 > len(blob):
                    break
                value = blob[pos:pos + 4]
                pos += 4
            else:
                # Group wire types are not expected in WebcastEnvelopeMessage and
                # cannot be skipped safely without implementing a full protobuf parser.
                break
            out.append((field_no, wire, value))
    except Exception:
        pass
    return out


def _wire_first(fields, field_no, wire=None, default=None):
    for fno, wt, value in fields or []:
        if fno == field_no and (wire is None or wt == wire):
            return value
    return default


def _wire_utf8(value):
    if not isinstance(value, (bytes, bytearray, memoryview)):
        return None
    try:
        return bytes(value).decode("utf-8").strip("\x00")
    except Exception:
        return None


def _wire_int(fields, field_no, default=None):
    value = _wire_first(fields, field_no, 0, default)
    try:
        return int(value) if value is not None else default
    except Exception:
        return default


def _wire_str(fields, field_no, default=None):
    value = _wire_first(fields, field_no, 2, None)
    text = _wire_utf8(value)
    return text if text not in (None, "") else default


def decode_webcast_envelope_wire(payload, outer_msg_id=None):
    """Decode WebcastEnvelopeMessage using the standalone v3.11 forensic decoder.

    The decoder is intentionally dependency-free so the exact same field mapping is used by
    live capture and offline replay. Generic wire numbers are never promoted to money.
    """
    result = forensic_decode_webcast_envelope(payload, outer_msg_id=outer_msg_id)
    if not result:
        return None
    # Backward-compatible diagnostic keys expected by Schema 4.0/export paths.
    result.setdefault("envelope_info_raw", None)
    result.setdefault("display_raw", result.get("display"))
    result.setdefault("protocol_methods", [result.get("common_method") or "WebcastEnvelopeMessage"])
    result.setdefault("protocol_hints", {})
    return result

def decode_inroom_banner_wire(payload, outer_msg_id=None):
    """Extract the raw JSON field from WebcastInRoomBannerMessage for diagnostics.

    TikTokLiveProto 0.2.0 currently exposes only ``common`` for this event even though
    the live wire also carries field #2 JSON data.  We retain that JSON because it can
    explain a box shown by TTLS when no Envelope frame is delivered.  This function never
    promotes a banner to an analytical treasure row and never guesses a coin total.
    """
    raw = bytes(payload or b"")
    if not raw:
        return None
    top = _wire_fields(raw)
    common_blob = _wire_first(top, 1, 2, b"")
    common = _wire_fields(common_blob)
    json_texts = []
    json_values = []
    for fno, wt, value in top:
        if fno != 2 or wt != 2:
            continue
        text = _wire_utf8(value)
        if not text:
            continue
        json_texts.append(text[:200000])
        try:
            json_values.append(json.loads(text))
        except Exception:
            pass
    if not json_texts:
        return None
    method = _wire_str(common, 1)
    common_msg_id = _wire_int(common, 2)
    common_room_id = _wire_int(common, 3)
    common_create_time = _wire_int(common, 4)
    joined = "\n".join(json_texts).lower()
    strong_tokens = (
        "treasure", "envelope", "lucky_box", "luckybox",
        "red_envelope", "redpacket", "treasure_box",
        "宝箱", "红包", "紅包",
    )
    return {
        "common_method": method or "WebcastInRoomBannerMessage",
        "wire_common_msg_id": str(common_msg_id) if common_msg_id not in (None, 0) else None,
        "wire_outer_msg_id": str(outer_msg_id) if outer_msg_id not in (None, "", 0) else None,
        "wire_common_room_id": str(common_room_id) if common_room_id not in (None, 0) else None,
        "wire_common_create_time": common_create_time,
        "json_texts": json_texts,
        "json_values": json_values,
        "strong_treasure_marker": any(token in joined for token in strong_tokens),
        "wire_payload_sha256": hashlib.sha256(raw).hexdigest(),
        "wire_payload_size_bytes": len(raw),
    }


class WireEnvelopeFallbackEvent:
    """Minimal event shim so rescued CLEAN rows keep msg/room/create_time identity."""
    def __init__(self, msg_id=None, room_id=None, create_time=None):
        self.common = SimpleNamespace(msg_id=msg_id, room_id=room_id, create_time=create_time)


def _wire_text_strings(data, max_items=120, max_depth=8):
    """Best-effort protobuf wire string extractor for UnknownEvent payload bytes.

    No schema is assumed. Length-delimited fields are decoded as UTF-8 when useful and
    recursively inspected as nested protobuf. This is intentionally diagnostic-safe:
    parse errors simply stop one branch and the original RAW hex remains preserved.
    """
    out = []
    seen = set()

    def add(blob):
        try:
            text = blob.decode("utf-8")
        except Exception:
            return
        text = text.strip("\x00\r\n\t ")
        if len(text) < 2 or len(text) > 2000:
            return
        printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
        if printable / max(1, len(text)) < 0.82:
            return
        if text not in seen:
            seen.add(text)
            out.append(text)

    def walk(blob, depth):
        if depth > max_depth or len(out) >= max_items:
            return
        pos = 0
        parsed_any = False
        try:
            while pos < len(blob) and len(out) < max_items:
                key, pos2 = _read_wire_varint(blob, pos)
                if key == 0:
                    break
                pos = pos2
                wire = key & 7
                if wire == 0:
                    _, pos = _read_wire_varint(blob, pos)
                elif wire == 1:
                    pos += 8
                elif wire == 2:
                    ln, pos = _read_wire_varint(blob, pos)
                    if ln < 0 or pos + ln > len(blob):
                        break
                    child = blob[pos:pos+ln]
                    pos += ln
                    add(child)
                    if child:
                        walk(child, depth + 1)
                elif wire == 5:
                    pos += 4
                else:
                    break
                parsed_any = True
                if pos > len(blob):
                    break
        except Exception:
            return
        if not parsed_any:
            add(blob)

    walk(bytes(data or b""), 0)
    return out[:max_items]



def _norm_proto_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _positive_int(value):
    try:
        n = int(value)
    except Exception:
        return None
    return n if n > 0 else None


def _embedded_envelope_wire_candidates(payload, envelope_id, max_depth=8):
    """Find an EnvelopeInfo-shaped protobuf nested under *any* websocket method.

    v2.24.4 only inspected methods whose names already looked like treasure traffic.  Portal
    creation can be gated or wrapped differently.  This scanner never guesses by a naked
    number: it requires the exact target EnvelopeID in field #1 of the same nested protobuf
    object and then reads the established EnvelopeInfo field numbers.
    """
    raw = bytes(payload or b"")
    eid = str(envelope_id or "").strip()
    if not raw or not eid or eid.encode("utf-8", "ignore") not in raw:
        return []
    out = []
    seen = set()

    def walk(blob, depth, path):
        if depth > max_depth or not blob:
            return
        fp = hashlib.sha256(blob).digest()[:12]
        if fp in seen:
            return
        seen.add(fp)
        fields = _wire_fields(blob)
        if not fields:
            return
        found_id = _wire_str(fields, 1)
        if found_id == eid:
            biz = _wire_int(fields, 2)
            diamond = _positive_int(_wire_int(fields, 5))
            people = _positive_int(_wire_int(fields, 6))
            # Cleanup-only EnvelopeInfo has the same ID but no positive amount.  Do not
            # report that as recovery evidence.
            if diamond is not None:
                portal = (biz == 4)
                legacy_compat = forensic_legacy_portal_compat(biz, diamond, people)
                out.append({
                    "envelope_id": eid,
                    "business_type": biz,
                    "business_kind": "portal" if portal else ("super_fan_box" if biz == 19 else "user_diamond" if biz == 1 else "other"),
                    "diamond_count": diamond,
                    "people_count": people,
                    "treasure_pool_coins": diamond,
                    "protocol_amount_coins": diamond,
                    "promotion_coins": None,
                    "recipient_count": people,
                    "total_spend_coins": diamond,
                    **legacy_compat,
                    "unpack_at": _wire_int(fields, 7),
                    "sender_user_id": _wire_str(fields, 8),
                    "sender_name": _wire_str(fields, 4),
                    "create_at": _wire_str(fields, 10),
                    "room_id": _wire_str(fields, 11),
                    "skin_id": _wire_int(fields, 13),
                    "recovery_method": "embedded_envelope_wire_exact_id",
                    "recovery_path": path,
                })
        for fno, wt, value in fields:
            if wt == 2 and isinstance(value, (bytes, bytearray)) and value:
                # Do not recurse into obviously human URLs/text unless they can contain
                # our exact ID; this keeps the hot path cheap on gift/user payloads.
                if eid.encode("utf-8", "ignore") in value or depth < 2:
                    walk(bytes(value), depth + 1, f"{path}.{fno}")

    walk(raw, 0, "$")
    return out


def _json_portal_candidates(payload, envelope_id):
    """Recover only explicitly keyed Portal values from JSON embedded in protobuf strings.

    A candidate must carry the exact EnvelopeID in the same JSON subtree and an explicit
    monetary key.  Generic values such as target=1000 remain diagnostic-only and can never
    fabricate a box amount.
    """
    raw = bytes(payload or b"")
    eid = str(envelope_id or "").strip()
    if not raw or not eid or eid.encode("utf-8", "ignore") not in raw:
        return []
    texts = _wire_text_strings(raw, max_items=200, max_depth=9)
    # A few protocols carry the JSON body as the whole payload rather than one field.
    try:
        direct = raw.decode("utf-8").strip()
        if direct and direct not in texts:
            texts.insert(0, direct)
    except Exception:
        pass
    out = []

    id_keys = {"envelopeid", "redenvelopeid", "treasureboxid"}
    amount_aliases = {
        "diamondcount": "diamond_count", "diamonds": "diamond_count",
        "coincount": "diamond_count", "coins": "diamond_count",
        "treasurepoolcoins": "treasure_pool_coins",
        "totalspendcoins": "total_spend_coins", "totalcoins": "total_spend_coins", "amount": "total_spend_coins",
    }
    diagnostic_aliases = {
        "promotioncoins": "promotion_coins", "portalcoins": "promotion_coins", "reachcoins": "promotion_coins",
    }
    other_aliases = {
        "peoplecount": "people_count", "recipientcount": "recipient_count", "usercount": "people_count",
        "businesstype": "business_type", "unpackat": "unpack_at", "opentime": "unpack_at",
        "senduserid": "sender_user_id", "senderuserid": "sender_user_id",
        "sendusername": "sender_name", "sendername": "sender_name",
        "roomid": "room_id", "createat": "create_at", "createdat": "create_at",
    }

    def visit(obj, path="$", depth=0):
        if depth > 12:
            return
        if isinstance(obj, dict):
            norm = {_norm_proto_key(k): v for k, v in obj.items()}
            explicit_id = next((str(norm[k]) for k in id_keys if k in norm and norm[k] not in (None, "")), None)
            if explicit_id == eid:
                row = {"envelope_id": eid, "recovery_method": "embedded_json_exact_id", "recovery_path": path}
                money_positive = False
                for k, field in amount_aliases.items():
                    if k not in norm:
                        continue
                    val = _positive_int(norm[k])
                    if val is not None:
                        row[field] = val
                        money_positive = True
                for k, field in diagnostic_aliases.items():
                    if k in norm:
                        val = _positive_int(norm[k])
                        if val is not None:
                            row[field] = val
                for k, field in other_aliases.items():
                    if k not in norm:
                        continue
                    v = norm[k]
                    if field in {"people_count", "recipient_count", "business_type", "unpack_at"}:
                        try:
                            v = int(v)
                        except Exception:
                            pass
                    row[field] = v
                if money_positive:
                    try:
                        biz = int(row.get("business_type")) if row.get("business_type") not in (None, "") else 4
                    except Exception:
                        biz = 4
                    row["business_type"] = biz
                    row["business_kind"] = "portal" if biz == 4 else "other"
                    diamond = _positive_int(row.get("diamond_count")) or _positive_int(row.get("treasure_pool_coins"))
                    people = _positive_int(row.get("people_count"))
                    explicit_promotion = _positive_int(row.get("promotion_coins"))
                    if diamond is not None:
                        row["diamond_count"] = diamond
                        row.setdefault("treasure_pool_coins", diamond)
                        row.setdefault("protocol_amount_coins", diamond)
                    if people is not None:
                        row["recipient_count"] = people
                    # Explicit JSON keys named promotionCoins/portalCoins/reachCoins are
                    # monetary evidence. In that narrower case the sum is not inferred
                    # from peopleCount and may populate total_spend_coins directly.
                    if _positive_int(row.get("total_spend_coins")) is None and diamond is not None:
                        if biz == 4 and explicit_promotion is not None:
                            row["total_spend_coins"] = diamond + explicit_promotion
                            row["total_spend_source"] = "embedded_json_explicit_coin_components"
                        else:
                            row["total_spend_coins"] = diamond
                    legacy_compat = forensic_legacy_portal_compat(biz, diamond, people)
                    for key, value in legacy_compat.items():
                        row.setdefault(key, value)
                    out.append(row)
            for k, v in obj.items():
                if isinstance(v, (dict, list, tuple)):
                    visit(v, f"{path}.{k}", depth + 1)
        elif isinstance(obj, (list, tuple)):
            for i, v in enumerate(obj):
                if isinstance(v, (dict, list, tuple)):
                    visit(v, f"{path}[{i}]", depth + 1)

    for text in texts:
        t = str(text or "").strip()
        if eid not in t or not t.startswith(("{", "[")):
            continue
        try:
            visit(json.loads(t))
        except Exception:
            continue
    return out


def recover_portal_from_payload(payload, envelope_id):
    """Return the strongest exact-ID Portal recovery candidate from an arbitrary message."""
    candidates = _embedded_envelope_wire_candidates(payload, envelope_id)
    candidates.extend(_json_portal_candidates(payload, envelope_id))
    if not candidates:
        return None

    def score(row):
        points = 0
        if _positive_int(row.get("total_spend_coins")) is not None: points += 100
        if _positive_int(row.get("diamond_count")) is not None: points += 60
        if _positive_int(row.get("promotion_coins")) is not None: points += 50
        if _positive_int(row.get("legacy_portal_total_coins")) is not None: points += 25
        if str(row.get("business_type")) == "4": points += 20
        if row.get("sender_user_id") or row.get("sender_name"): points += 10
        return points
    return max(candidates, key=score)


def _unknown_message_rows(event):
    raw = primitive(event)
    rows = []

    def walk(x, depth=0):
        if depth > 8:
            return
        if isinstance(x, dict):
            method = x.get("method")
            payload = x.get("payload")
            if method and isinstance(payload, dict) and payload.get("encoding") == "hex" and payload.get("data"):
                rows.append({"method": str(method), "payload_hex": str(payload.get("data")), "msg_id": x.get("msg_id")})
            for v in x.values():
                if isinstance(v, (dict, list, tuple)):
                    walk(v, depth + 1)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v, depth + 1)
    walk(raw)
    return rows


def portal_result_payload_info(event):
    matches = []
    for row in _unknown_message_rows(event):
        if "EnvelopePortal" not in str(row.get("method") or ""):
            continue
        try:
            payload = bytes.fromhex(row.get("payload_hex") or "")
        except Exception:
            payload = b""
        strings = _wire_text_strings(payload)
        texts = _text_candidates_from_primitive(strings, limit=40)
        message = next((x for x in texts if "portal" in x.lower()), texts[0] if texts else "")
        ascii_ids = []
        for m in re.findall(rb"(?<!\d)\d{15,22}(?!\d)", payload):
            val = m.decode("ascii", "ignore")
            if val and val not in ascii_ids:
                ascii_ids.append(val)
        matches.append({
            "method": row.get("method"),
            "msg_id": str(row.get("msg_id") or "") or None,
            "message": message,
            "texts": texts,
            "ascii_id_candidates": ascii_ids[:24],
            "payload_size_bytes": len(payload),
            # The full payload remains in selective RAW; CLEAN intentionally stores no hex blob.
            "payload_fingerprint": __import__("hashlib").sha256(payload).hexdigest() if payload else None,
            "_payload_bytes": payload,
        })
    if not matches:
        info = tiktok_system_info(event)
        return {
            "method": None, "msg_id": msg_id_of(event), "message": info.get("message") or "",
            "texts": info.get("texts") or [], "ascii_id_candidates": [], "payload_size_bytes": 0,
            "payload_fingerprint": None, "_payload_bytes": b"",
        }
    # There should be one EnvelopePortal message; prefer the one with human text.
    matches.sort(key=lambda x: (not bool(x.get("message")), -int(x.get("payload_size_bytes") or 0)))
    return matches[0]


def envelope_lifecycle(info):
    if not isinstance(info, dict):
        return "unknown"
    display = info.get("display")
    try:
        d = int(display)
    except Exception:
        d = None
    if d == 1:
        return "sent"
    if d == 2:
        return "cleanup"
    return "update"


def tiktok_system_info(event):
    raw = primitive(event)
    texts = _text_candidates_from_primitive(raw)
    common = common_obj(event)
    message = texts[0] if texts else ""
    decoded = bool(message) and not _looks_protocol_placeholder(message)
    return {
        "event_class": event.__class__.__name__,
        "common_method": primitive(safe_get(common, "method", default=None)) if common is not None else None,
        "message": message if decoded else "",
        "message_candidate": message,
        "decoded": decoded,
        "texts": texts,
        "protocol_methods": protocol_methods(event),
        "protocol_hints": protocol_field_hints(event),
    }

PARSER_EVENT_COUNTS = Counter()

class CompactTikTokLiveHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = record.getMessage()
            with PARSER_ERROR_LOG.open("a", encoding="utf-8") as f:
                f.write(f"[{now_iso()}] {msg}\n")
                if record.exc_info:
                    import traceback as _tb
                    _tb.print_exception(*record.exc_info, file=f)
                f.write("\n")
            if record.levelno >= logging.ERROR:
                short_type = "TikTokLive"
                m = re.search(r"Failed to parse ([A-Za-z0-9_]+)", msg)
                if m:
                    short_type = m.group(1)
                    PARSER_EVENT_COUNTS[short_type] += 1
                elif "parse" in msg.lower():
                    PARSER_EVENT_COUNTS["unknown_parse_error"] += 1
                print(
                    color(
                        f"[{datetime.now().strftime('%H:%M:%S')}] ⚠ {tr('parser_error')}  {short_type}  "
                        f"{tr('parser_logged')}",
                        ANSI_YELLOW
                    ),
                    flush=True
                )
        except Exception:
            pass

def install_compact_tiktoklive_logging():
    try:
        for name in ("TikTokLive", "tiktoklive"):
            lg = logging.getLogger(name)
            lg.handlers.clear()
            h = CompactTikTokLiveHandler()
            h.setLevel(logging.ERROR)
            lg.addHandler(h)
            lg.setLevel(logging.ERROR)
            lg.propagate = False
    except Exception:
        pass

install_compact_tiktoklive_logging()

class Collector:
    def __init__(self, target: str):
        self.target = normalize_target(target)
        self.client = None
        self.started = now_dt()
        # Include milliseconds + PID so multiple Collector instances can safely
        # start on the same target at nearly the same time without sharing files.
        stamp = self.started.strftime("%Y%m%d_%H%M%S_%f")[:-3]
        day = self.started.strftime("%Y-%m-%d")
        safe_name = self.target.lstrip("@").replace("/", "_")
        base_name = f"{safe_name}_{stamp}_p{os.getpid()}"
        self.collector_session_id = base_name
        candidate = DATA / day / base_name
        suffix = 1
        while candidate.exists():
            suffix += 1
            candidate = DATA / day / f"{base_name}_{suffix}"
        self.session_dir = candidate
        self.session_dir.mkdir(parents=True, exist_ok=False)

        # v2.17.0: machine-facing events stay self-contained and descriptive.
        # They are plain JSONL while live (for incremental GUI/API reads) and gzip-compressed at session end.
        # No user/gift table is required to understand an event record.
        self.all_jsonl = self.session_dir / "events_all.jsonl"  # legacy name; no longer written by default
        self.raw_jsonl = self.session_dir / "events_raw.jsonl.gz"
        self.clean_jsonl = self.session_dir / "events_clean.jsonl"
        # Legacy v2.16 reference-file attributes are kept only so an older GUI path remains harmless.
        # v2.17 does not write them.
        self.users_jsonl = self.session_dir / "users.jsonl"
        self.gifts_jsonl = self.session_dir / "gifts.jsonl"
        self.csv_dir = self.session_dir / "csv"
        self.event_counts_file = self.session_dir / "event_counts.json"
        self.log = self.session_dir / "collector.log"
        self.gift_catalog_summary_file = self.session_dir / "gift_catalog_summary.json"
        self.protocol_watch_file = self.session_dir / "protocol_watch.jsonl.gz"
        # v2.24.4: dedicated low-volume evidence for treasure-box transport/parser failures.
        # It is separate from selective RAW so a critical Envelope frame cannot be sampled away.
        self.treasure_wire_watch_file = self.session_dir / "treasure_wire_watch.jsonl.gz"
        # v3.14: compact live index for GUI/operator inspection. Raw evidence remains in
        # treasure_wire_watch/wire_messages; this JSON only points at nearby candidate methods.
        self.treasure_diagnostics_file = self.session_dir / "treasure_diagnostics_latest.json"
        self._treasure_diagnostics_by_id = {}
        # v2.25.0 diagnostic capture: preserve every unique inner Webcast method payload before
        # TikTokLive converts it into a typed event, and preserve the raw WebSocket frame in the
        # patched vendored transport before WebcastPushFrame parsing. These files are diagnostic
        # only and never participate in GUI/business semantics.
        self.wire_messages_file = self.session_dir / "wire_messages.jsonl.gz"
        self.websocket_messages_file = self.session_dir / "websocket_messages_preparse.jsonl.gz"
        os.environ["TLC_WS_PREPARSE_CAPTURE_PATH"] = str(self.websocket_messages_file)
        os.environ["TLC_WS_PREPARSE_CAPTURE_MAX_BYTES"] = str(WEBSOCKET_MESSAGE_CAPTURE_MAX_BYTES)
        self.gift_catalog_raw = None
        self.gift_catalog_by_id = {}
        self.user_registry = {}
        self.gift_registry = {}
        self.raw_seen = Counter()
        # Persistent, project-local cache learned only from Japanese strings actually returned
        # by TikTok realtime events. It never leaves this Portable folder.
        self.gift_ja_learned_file = CONFIG / "gift_names_ja_learned.json"
        self.gift_ja_bundled_file = BASE / "gift_names_ja.json"
        self.gift_ja_cache_file = CONFIG / "gift_catalog_ja_cache.json"
        self.gift_ja_override_file = CONFIG / "gift_names_ja_override.json"
        self.gift_ja_conflict_file = CONFIG / "gift_names_ja_conflicts.jsonl"
        self.gift_ja_bundled = _load_ja_alias_file(self.gift_ja_bundled_file)
        self.gift_ja_cache = _load_ja_alias_file(self.gift_ja_cache_file)
        self.gift_ja_cache_details = _load_ja_catalog_details(self.gift_ja_cache_file)
        self.gift_ja_override = _load_ja_alias_file(self.gift_ja_override_file)
        self.gift_ja_learned = _load_ja_alias_file(self.gift_ja_learned_file)
        self._gift_ja_external_stamp = None

        self.counts_all = Counter()
        self.counts_raw = Counter()
        self.counts_clean = Counter()
        self.storage_errors = Counter()

        self.structured = []
        self.room_id = None
        # Schema 3.4 separates one Collector process/session from TikTok room identity.
        # A session may traverse rooms after a remote restart; one room may also be seen
        # by multiple Collector sessions.  Keep connection segments and aggregate rooms.
        self.room_connection_segments = []
        self._open_room_segment = None
        self.unknown_method_counts = Counter()

        # exact dedupe: TikTok's own msg_id
        self.seen_msg_ids = set()

        # for events lacking msg_id: very conservative fallback fingerprint
        self.seen_fallback = set()

        # v2.24.4 treasure-wire insurance. WebsocketResponseEvent is emitted once per
        # inner message while carrying the same outer batch, so process each batch once.
        self._treasure_wire_seen_batches = set()
        self._treasure_wire_seen_messages = set()
        self._wire_capture_seen_messages = set()
        self._treasure_watch_initialized = False
        self._parsed_envelope_msg_ids = set()
        self._parsed_envelope_ids = set()
        self._treasure_fallback_tasks = set()
        self._last_positive_wire_envelope_monotonic = None
        # v2.25.0: keep a bounded raw inner-message ring so an orphan Portal cleanup can
        # search *all* method names for the same EnvelopeID. This is in-memory only and
        # never changes normal comment/gift storage.
        self._portal_wire_ring = deque()
        self._portal_wire_ring_bytes = 0
        self._portal_recovered_ids = set()
        self._portal_probe_tasks = set()
        # v3.11: correlate lifecycle messages by EnvelopeID without inventing money.
        # Only a previously observed positive protocol amount can enrich a later cleanup.
        self._envelope_amount_state = {}
        self._wire_method_counts = Counter()
        self._wire_method_first_seen = {}

        # Console display only. Collection/storage are NEVER filtered.
        # 0=all/default, 1=comments, 2=gifts, 3=joins,
        # 4=likes, 5=shares/follows, 6=system/status
        self.display_mode = 0

        # Fixed-view paging for modes 1..6.
        # None = follow newest page; integer = fixed historical page index.
        self.page_cursor = {i: None for i in range(1, 7)}
        self.pending_new = Counter()

        # v2.19.0 connection/session continuity state. A Collector object owns one
        # session directory for its whole lifetime, including every reconnect.
        self.stop_requested = False
        self.connection_state = "starting"
        self.reconnect_attempt = 0
        self.reconnect_started_at = None
        self.last_disconnect_at = None
        self.last_connected_at = None
        self.total_downtime_seconds = 0.0
        self.disconnect_count = 0
        self.last_disconnect_reason = ""
        self.end_reason = None
        self._stop_event = None

    def _register_room_connection(self, room_id):
        rid = str(room_id) if room_id not in (None, "", 0) else None
        if not rid:
            return
        now = now_iso()
        seg = {
            "room_id": rid,
            "connected_at": now,
            "disconnected_at": None,
            "disconnect_reason": None,
        }
        self.room_connection_segments.append(seg)
        self._open_room_segment = seg

    def _close_room_connection(self, reason=None):
        seg = self._open_room_segment
        if isinstance(seg, dict) and not seg.get("disconnected_at"):
            seg["disconnected_at"] = now_iso()
            seg["disconnect_reason"] = str(reason) if reason not in (None, "") else None
        self._open_room_segment = None

    def room_model_snapshot(self):
        by_room = {}
        for seg in self.room_connection_segments:
            rid = str(seg.get("room_id") or "")
            if not rid:
                continue
            cur = by_room.setdefault(rid, {
                "room_id": rid, "first_connected_at": seg.get("connected_at"),
                "last_connected_at": seg.get("connected_at"), "connect_count": 0,
            })
            cur["connect_count"] += 1
            if seg.get("connected_at") and (not cur.get("first_connected_at") or seg["connected_at"] < cur["first_connected_at"]):
                cur["first_connected_at"] = seg["connected_at"]
            if seg.get("connected_at") and (not cur.get("last_connected_at") or seg["connected_at"] > cur["last_connected_at"]):
                cur["last_connected_at"] = seg["connected_at"]
        rooms = list(by_room.values())
        rooms.sort(key=lambda x: x.get("first_connected_at") or "")
        ids = [x["room_id"] for x in rooms]
        return {
            "room_id": ids[0] if len(ids) == 1 else None,
            "primary_room_id": str(self.room_id) if self.room_id else (ids[-1] if ids else None),
            "room_ids": ids,
            "rooms": rooms,
            "room_connection_segments": [dict(x) for x in self.room_connection_segments],
        }

    def request_stop(self):
        """Mark an operator-requested stop before disconnecting the current client."""
        self.stop_requested = True
        self.connection_state = "stopping"
        ev = self._stop_event
        if ev is not None:
            try:
                ev.set()
            except Exception:
                pass

    def connection_snapshot(self):
        now = now_dt()
        downtime = float(self.total_downtime_seconds or 0.0)
        if self.reconnect_started_at is not None:
            try:
                downtime += max(0.0, (now - self.reconnect_started_at).total_seconds())
            except Exception:
                pass
        return {
            "transport": self.transport.snapshot() if hasattr(self, "transport") else None,
            "state": self.connection_state,
            "attempt": int(self.reconnect_attempt or 0),
            "disconnect_count": int(self.disconnect_count or 0),
            "reconnecting_since": self.reconnect_started_at.isoformat() if self.reconnect_started_at else None,
            "last_disconnect_at": self.last_disconnect_at.isoformat() if self.last_disconnect_at else None,
            "last_connected_at": self.last_connected_at.isoformat() if self.last_connected_at else None,
            "downtime_seconds": round(downtime, 3),
            "last_reason": self.last_disconnect_reason or None,
            "end_reason": self.end_reason,
            "stop_requested": bool(self.stop_requested),
        }

    def _status_event(self, phase, **extra):
        payload = {"type": "status", "phase": str(phase), **extra}
        try:
            self.write_clean("status", None, payload)
        except Exception as e:
            self.write_log(f"STATUS EVENT ERROR: {e!r}")

    def _begin_reconnect(self, reason):
        # A transport failure does not always emit DisconnectEvent. Close the current
        # room segment here as well; _close_room_connection is idempotent.
        self._close_room_connection(reason)
        self.connection_state = "reconnecting"
        self.last_disconnect_reason = str(reason or "unexpected_disconnect")
        self.last_disconnect_at = now_dt()
        self.disconnect_count += 1
        if self.reconnect_started_at is None:
            self.reconnect_started_at = self.last_disconnect_at

    def refresh_gift_catalog(self, save=True, log_status=True):
        """Index TikTokLive client.gift_info by gift ID and optionally persist the exact JSON-safe catalog."""
        try:
            raw = primitive(safe_get(self.client, "gift_info", default=None))
            if raw in (None, {}, []):
                self.write_log("GIFT CATALOG unavailable")
                return False
            index = build_gift_catalog_index(raw)
            self.gift_catalog_raw = raw
            self.gift_catalog_by_id = index
            jp_count = sum(1 for x in index.values() if x.get("name_ja"))
            self.write_log(f"GIFT CATALOG indexed={len(index)} japanese={jp_count}") if log_status else None

            # Persist only a compact ID/name/price/image index. The Japanese
            # catalog updater uses this as a trustworthy resolver for BetterTok
            # slugs; it prevents numeric title suffixes such as happy-hat-26
            # from being mistaken for TikTok gift IDs.
            try:
                hint_path = CONFIG / "gift_catalog_tiktok_index.json"
                hint_tmp = hint_path.with_suffix(".json.tmp")
                hint_payload = {
                    "_schema": 1,
                    "_captured_at": now_iso(),
                    "_gift_count": len(index),
                    "by_gift_id": {
                        str(gid): {
                            "gift_id": str(gid),
                            "en": row.get("catalog_name") or "",
                            "coins": row.get("diamond_count"),
                            "image": row.get("image_url") or "",
                            "images": row.get("image_urls") or [],
                        }
                        for gid, row in index.items()
                    },
                }
                hint_tmp.write_text(json.dumps(hint_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(hint_tmp, hint_path)
            except Exception as e:
                self.write_log(f"GIFT CATALOG compact-index warning: {e!r}")

            if save:
                # Do not persist TikTok's multi-megabyte 654-gift raw catalog for every room.
                # The full catalog remains in memory for lookup; only a tiny diagnostic summary
                # and actually observed gifts are written to disk.
                self.gift_catalog_summary_file.write_text(
                    json.dumps({
                        "collector_version": VERSION,
                        "captured_at": now_iso(),
                        "target": self.target,
                        "room_id": str(self.room_id) if self.room_id else None,
                        "requested_locale": {"language": "ja-JP", "region": "JP", "timezone": "Asia/Tokyo"},
                        "indexed_gifts": len(index),
                        "catalog_japanese_named_gifts": jp_count,
                        "japanese_named_gifts": jp_count,  # backward-compatible alias
                        "name_coverage_note": "catalog_japanese_named_gifts counts TikTok catalog-native JA names only; event/cache/bundled fallbacks are reported at session export",
                        "storage_note": "full catalog kept in memory only; observed gift dimensions are stored in events_clean",
                    }, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                self.storage_errors["gift_catalog_summary_saved"] += 1
            return True
        except Exception as e:
            self.storage_errors["gift_catalog_write_failed"] += 1
            self.write_log(f"GIFT CATALOG ERROR: {e!r}")
            return False

    def gift_catalog_entry(self, gift_id):
        gid = str(gift_id or "")
        if not gid:
            return None
        if not self.gift_catalog_by_id:
            # ConnectEvent normally builds this; this fallback also handles library timing changes.
            self.refresh_gift_catalog(save=False, log_status=False)
        return self.gift_catalog_by_id.get(gid)

    @staticmethod
    def _valid_gift_ja(value, source=None):
        s = str(value or "").strip()
        if not _contains_japanese(s) or not (1 <= len(s) <= 80) or re.search(r"[{}]|\ufffd|ポイント[)）]",s):
            return False
        if s in GIFT_JA_REJECT_EXACT or any(token in s for token in GIFT_JA_REJECT_PARTS):
            return False
        if source:
            p = str(source).lower()
            if any(tok in p for tok in (
                "color_info", "color_name", "avg_color", "color_values", ".color.",
                "nickname", "bio", "signature", "comment", "display_id", "unique_id",
                "badge", "fan_club", "fans_club",
            )):
                return False
            direct_name = any(p.endswith(suf) for suf in (
                ".gift.name", ".gift.gift_name", ".gift.display_name",
                ".gift.localized_name", ".gift.name_ja", ".gift.ja_name", ".gift.title",
            ))
            display_source = any(tok in p for tok in (
                "display_text_for_audience", "display_text_for_sender",
                "display_text_for_anchor", "tray_display_text", "display_text", "gift_value",
            ))
            if not direct_name and not display_source:
                return False
        return True

    def _refresh_external_gift_ja(self):
        try:
            stamp = (
                self.gift_ja_cache_file.stat().st_mtime_ns if self.gift_ja_cache_file.exists() else 0,
                self.gift_ja_override_file.stat().st_mtime_ns if self.gift_ja_override_file.exists() else 0,
            )
            if stamp != self._gift_ja_external_stamp:
                self.gift_ja_cache = _load_ja_alias_file(self.gift_ja_cache_file)
                self.gift_ja_cache_details = _load_ja_catalog_details(self.gift_ja_cache_file)
                self.gift_ja_override = _load_ja_alias_file(self.gift_ja_override_file)
                self._gift_ja_external_stamp = stamp
        except Exception:
            pass

    def known_gift_ja(self, gift_id=None, english_name=None):
        self._refresh_external_gift_ja()
        gid=str(gift_id or '')
        en=str(english_name or '').strip()
        candidates=[]

        def add(mapping, source, rank):
            if gid:
                v=(mapping.get('by_gift_id') or {}).get(gid)
                if self._valid_gift_ja(v): candidates.append((rank,str(v).strip(),source))
            if en:
                v=(mapping.get('by_english_name') or {}).get(en)
                if self._valid_gift_ja(v): candidates.append((rank,str(v).strip(),source))

        # User override is absolute. Realtime learning is high confidence only
        # after the strict structural filter above.
        add(self.gift_ja_override, 'manual_ja_override', 1000)

        # Realtime-learned names are trusted only when the learned record carries
        # a structurally safe GiftEvent source path. Legacy learned files without
        # provenance are intentionally ignored rather than guessed.
        if gid:
            learned_details = self.gift_ja_learned.get('details_by_gift_id') or {}
            learned_row = learned_details.get(gid) if isinstance(learned_details, dict) else None
            if isinstance(learned_row, dict):
                lv = learned_row.get('name_ja')
                lp = learned_row.get('source_path')
                if self._valid_gift_ja(lv, source=lp):
                    candidates.append((200, str(lv).strip(), 'learned_event_ja'))
        if gid:
            row=(self.gift_ja_cache_details or {}).get(gid) or {}
            v=row.get('name_ja')
            if self._valid_gift_ja(v):
                rank=_ja_catalog_row_rank(row)
                src=str(row.get('source') or 'synced_ja_catalog')
                candidates.append((rank,str(v).strip(),src))
        add(self.gift_ja_bundled, 'bundled_ja_fallback', 350)
        if not candidates:
            return None, None
        candidates.sort(key=lambda x:x[0], reverse=True)
        _,name,source=candidates[0]
        return name, source

    def remember_gift_ja(self, gift_id=None, english_name=None, japanese_name=None, source=None):
        ja = str(japanese_name or '').strip()
        if not self._valid_gift_ja(ja, source=source):
            return False
        gid = str(gift_id or '')
        en = str(english_name or '').strip()

        # Never let heuristic realtime extraction silently overwrite a trusted
        # manual/region/detail/seed name. Record the disagreement for audit.
        trusted = []
        if gid:
            v = (self.gift_ja_override.get('by_gift_id') or {}).get(gid)
            if self._valid_gift_ja(v):
                trusted.append(('manual', str(v).strip()))
            row = (self.gift_ja_cache_details or {}).get(gid) or {}
            v = row.get('name_ja')
            if self._valid_gift_ja(v) and _ja_catalog_row_rank(row) >= 300:
                trusted.append((str(row.get('source') or 'catalog'), str(v).strip()))
            v = (self.gift_ja_bundled.get('by_gift_id') or {}).get(gid)
            if self._valid_gift_ja(v):
                trusted.append(('bundled', str(v).strip()))
        if en:
            v = (self.gift_ja_override.get('by_english_name') or {}).get(en)
            if self._valid_gift_ja(v):
                trusted.append(('manual', str(v).strip()))
            v = (self.gift_ja_bundled.get('by_english_name') or {}).get(en)
            if self._valid_gift_ja(v):
                trusted.append(('bundled', str(v).strip()))

        conflicting = [(src, name) for src, name in trusted if name != ja]
        if conflicting:
            try:
                rec = {
                    "captured_at": now_iso(), "gift_id": gid or None,
                    "english_name": en or None, "candidate_ja": ja,
                    "source_path": source, "trusted": conflicting,
                }
                with open(self.gift_ja_conflict_file, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(rec, ensure_ascii=False, separators=(',', ':')) + '\n')
            except Exception:
                pass
            self.storage_errors['gift_ja_learn_conflict_blocked'] += 1
            return False

        changed = False
        by_id = self.gift_ja_learned.setdefault('by_gift_id', {})
        by_en = self.gift_ja_learned.setdefault('by_english_name', {})
        details = self.gift_ja_learned.setdefault('details_by_gift_id', {})
        if gid and by_id.get(gid) != ja:
            by_id[gid] = ja
            changed = True
        if en and by_en.get(en) != ja:
            by_en[en] = ja
            changed = True
        if gid:
            new_detail = {
                "gift_id": gid, "english_name": en or None, "name_ja": ja,
                "source_path": source, "learned_at": now_iso(),
            }
            if details.get(gid) != new_detail:
                details[gid] = new_detail
                changed = True
        if not changed:
            return False
        try:
            payload = {
                '_schema': 2,
                '_note': 'Auto-learned only from structurally safe TikTok GiftEvent name/display fields. UI fallback only; RAW is untouched.',
                '_updated_at': now_iso(),
                '_last_source': source,
                'by_gift_id': dict(sorted(by_id.items())),
                'by_english_name': dict(sorted(by_en.items())),
                'details_by_gift_id': dict(sorted(details.items())),
            }
            tmp = self.gift_ja_learned_file.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp, self.gift_ja_learned_file)
            self.storage_errors['gift_ja_learned_saved'] += 1
            return True
        except Exception as e:
            self.storage_errors['gift_ja_learned_write_failed'] += 1
            self.write_log(f'GIFT JA LEARN ERROR: {e!r}')
            return False

    @staticmethod
    def _user_key(user):
        if not isinstance(user, dict):
            return None
        return str(
            user.get("user_id") or user.get("unique_id") or user.get("display_id") or user.get("nickname") or ""
        ) or None

    @staticmethod
    def _compact_user_profile(user):
        if not isinstance(user, dict):
            return None
        # User metadata is stored once in users.jsonl instead of repeated in every event.
        mapping = {
            "id": user.get("user_id"), "s": user.get("sec_uid"), "uid": user.get("unique_id"),
            "d": user.get("display_id"), "n": user.get("nickname"), "lv": user.get("user_level"),
            "av": user.get("avatar_url"),
            "fc": user.get("fan_club_name"), "fcl": user.get("fan_club_level"),
            "ver": True if user.get("verified") else None,
            "fg": user.get("following_count"), "fr": user.get("follower_count"),
            "mod": True if user.get("is_moderator") else None,
            "sub": True if user.get("is_subscriber") else None,
        }
        return {k: v for k, v in mapping.items() if v not in (None, "", False, [], {})}

    def register_user(self, user):
        key = self._user_key(user)
        if not key:
            return None
        profile = self._compact_user_profile(user) or {}
        # A source without an avatar must never erase a previously observed one.
        previous = self.user_registry.get(key) or {}
        if 'av' not in profile and previous.get('av'):
            profile['av'] = previous['av']
        if self.user_registry.get(key) == profile:
            return key
        self.user_registry[key] = profile
        self.append_jsonl(self.users_jsonl, {"u": key, "p": profile}, "user_profile")
        return key

    @staticmethod
    def _compact_gift_profile(gift):
        if not isinstance(gift, dict):
            return None
        mapping = {
            "id": gift.get("gift_id"), "n": gift.get("name"), "en": gift.get("name_en"),
            "ja": gift.get("name_ja"), "cat": gift.get("catalog_name"), "dn": gift.get("display_name"),
            "lk": gift.get("localization_key"), "src": gift.get("name_source"),
            "v": gift.get("diamond_count"), "img": gift.get("image_url") or gift.get("icon_url"),
        }
        return {k: v for k, v in mapping.items() if v not in (None, "", False, [], {})}

    def register_gift(self, gift):
        if not isinstance(gift, dict):
            return None
        key = str(gift.get("gift_id") or gift.get("name_en") or gift.get("name") or "") or None
        if not key:
            return None
        profile = self._compact_gift_profile(gift) or {}
        if self.gift_registry.get(key) == profile:
            return key
        self.gift_registry[key] = profile
        self.append_jsonl(self.gifts_jsonl, {"g": key, "p": profile}, "gift_profile")
        return key

    @staticmethod
    def _compact_emotes(emotes):
        out = []
        for e in emotes or []:
            if not isinstance(e, dict):
                continue
            row = {}
            if e.get("emote_id"): row["id"] = e.get("emote_id")
            if e.get("name"): row["n"] = e.get("name")
            if e.get("image_url"): row["i"] = e.get("image_url")
            if row: out.append(row)
        return out

    def compact_clean_record(self, kind, event, structured, captured_at):
        row = {"t": int(now_dt().timestamp() * 1000), "k": kind}
        mid = msg_id_of(event)
        if mid: row["id"] = mid
        ct = create_time_of(event)
        if ct not in (None, ""): row["ct"] = ct
        user = structured.get("user") if isinstance(structured, dict) else None
        uk = self.register_user(user)
        if uk: row["u"] = uk

        if kind in ("comment", "emote_chat"):
            msg = structured.get("message") or ""
            if msg: row["m"] = msg
            if structured.get("language"): row["l"] = structured.get("language")
            em = self._compact_emotes(structured.get("emotes"))
            if em: row["e"] = em
            ck = structured.get("content_kind")
            if ck and ck != "text": row["ck"] = ck
            if structured.get("unrecognized_emote"): row["ue"] = 1
        elif kind == "gift":
            gift = structured.get("gift") or {}
            gk = self.register_gift(gift)
            if gk: row["g"] = gk
            q = int(gift.get("quantity") or 1)
            if q != 1: row["q"] = q
        elif kind == "like":
            if structured.get("count") not in (None, 0): row["c"] = structured.get("count")
            if structured.get("total") is not None: row["n"] = structured.get("total")
        elif kind in {"treasure_box", "envelope"}:
            box = structured.get("envelope") or structured.get("treasure_box") or {}
            if box.get("envelope_id"): row["eid"] = box.get("envelope_id")
            if box.get("diamond_count") not in (None, 0, ""): row["d"] = box.get("diamond_count")
            if box.get("people_count") not in (None, 0, ""): row["p"] = box.get("people_count")
            if box.get("unpack_at") not in (None, ""): row["open"] = box.get("unpack_at")
            if box.get("business_type") not in (None, ""): row["bt"] = box.get("business_type")
            if box.get("business_kind"): row["bk"] = box.get("business_kind")
            if box.get("lifecycle"): row["lc"] = box.get("lifecycle")
            if box.get("total_spend_coins") not in (None, ""): row["spend"] = box.get("total_spend_coins")
        elif kind == "connect":
            row["room"] = structured.get("room_id")
        elif kind == "status":
            if structured.get("phase"): row["phase"] = structured.get("phase")
            if structured.get("reason"): row["reason"] = structured.get("reason")
            if structured.get("attempt") is not None: row["attempt"] = structured.get("attempt")
            if structured.get("delay_seconds") is not None: row["delay"] = structured.get("delay_seconds")
            if structured.get("downtime_seconds") is not None: row["down"] = structured.get("downtime_seconds")
            if structured.get("disconnect_count") is not None: row["dc"] = structured.get("disconnect_count")
        return row

    def append_gzip_jsonl(self, path: Path, obj, counter_key=None):
        try:
            # Open/close per diagnostic row. Concatenated gzip members are standard and this
            # keeps the file readable even if the process is killed mid-session.
            with gzip.open(path, "at", encoding="utf-8", compresslevel=6) as f:
                f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            if counter_key:
                self.storage_errors[f"{counter_key}_saved"] += 1
            return True
        except Exception as e:
            key = counter_key or path.name
            self.storage_errors[f"{key}_write_failed"] += 1
            self.write_log(f"STORAGE ERROR {path.name}: {e!r}")
            return False

    def should_store_raw(self, kind):
        self.raw_seen[kind] += 1
        n = self.raw_seen[kind]
        if RAW_MODE == "off":
            return False
        if RAW_MODE == "full":
            return True
        # Unknown protocol messages are the most valuable diagnostics and are retained
        # until the global compressed diagnostic cap is reached. Known high-frequency
        # events are only sampled; their full analytical dimensions live in CLEAN.
        if kind in {"unknown", "envelope", "treasure_box", "tt_system", "portal_result"}:
            return True
        first = RAW_FIRST_BY_KIND.get(kind, RAW_FIRST_DEFAULT)
        every = RAW_EVERY_BY_KIND.get(kind, RAW_EVERY_DEFAULT)
        return n <= first or (every > 0 and n % every == 0)

    def finalize_storage(self):
        # The self-contained event stream stays plain text while live for incremental GUI/API reads,
        # then becomes one gzip file. Repeated JSON field names and repeated user metadata compress
        # extremely well without requiring database-style reference tables.
        path = self.clean_jsonl
        try:
            if path.exists() and path.stat().st_size > 0:
                gz = Path(str(path) + ".gz")
                with path.open("rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                path.unlink()
                self.storage_errors["events_clean_compressed"] += 1
        except Exception as e:
            self.storage_errors["events_clean_compress_failed"] += 1
            self.write_log(f"COMPRESS ERROR {path.name}: {e!r}")

    def append_jsonl(self, path: Path, obj, counter_key=None):
        try:
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
                f.flush()
            if counter_key:
                self.storage_errors[f"{counter_key}_saved"] += 1
            return True
        except Exception as e:
            key = counter_key or path.name
            self.storage_errors[f"{key}_write_failed"] += 1
            try:
                with self.log.open("a", encoding="utf-8") as f:
                    f.write(f"[{now_iso()}] STORAGE ERROR {path.name}: {e!r}\n")
            except Exception:
                pass
            return False

    def write_log(self, msg):
        line = f"[{now_iso()}] {msg}"
        if not shadow_quiet_mode():
            try:
                print(line, flush=True)
            except (UnicodeEncodeError, OSError):
                pass
        try:
            with self.log.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            self.storage_errors["collector_log_write_failed"] += 1

    def all_envelope(self, event):
        inner = safe_get(event, "event", "response", "data", default=None)
        source = inner if inner is not None else event
        common = common_obj(source)
        method = safe_get(common, "method", default=None) or safe_get(source, "method", default=None)
        return {
            "event_class": source.__class__.__name__,
            "wrapper_class": event.__class__.__name__,
            "method": str(method) if method not in (None, "") else None,
        }

    def write_all(self, event):
        # v2.17.0: universal event layer is a live counter, not another per-event disk stream.
        # This removes a redundant high-frequency file while preserving integrity counts.
        self.counts_all["received"] += 1
        env = self.all_envelope(event)
        self.counts_all["counted"] += 1
        method = env.get("method") or env.get("event_class") or "unknown"
        self.counts_all[f"method:{method}"] += 1
        return env

    def current_source(self):
        forced = str(os.environ.get("TLC_SOURCE_MODE") or "").strip().lower()
        if forced in {"anonymous", "authenticated"}:
            return forced
        try:
            mode = str(getattr(self.transport, "auth_mode", "") or "").strip().lower()
            if mode in {"anonymous", "authenticated"}:
                return mode
        except Exception:
            pass
        return "anonymous"

    def raw_envelope(self, kind, event):
        event_room = room_id_of(event)
        return {
            "t": now_iso(), "k": kind, "sid": self.collector_session_id, "source": self.current_source(),
            "room": str(event_room) if event_room not in (None, "", 0) else (str(self.room_id) if self.room_id else None),
            "id": msg_id_of(event), "ct": create_time_of(event),
            "class": event.__class__.__name__, "raw": primitive(event),
        }

    def write_raw(self, kind, event):
        self.counts_raw[f"{kind}_received"] += 1
        if not self.should_store_raw(kind):
            self.counts_raw[f"{kind}_diagnostic_skipped"] += 1
            return None
        try:
            if RAW_MODE != "full" and self.raw_jsonl.exists() and self.raw_jsonl.stat().st_size >= RAW_DIAGNOSTIC_MAX_BYTES:
                self.counts_raw[f"{kind}_diagnostic_cap_skipped"] += 1
                return None
        except Exception:
            pass
        env = self.raw_envelope(kind, event)
        if self.append_gzip_jsonl(self.raw_jsonl, env, "raw"):
            self.counts_raw[kind] += 1
        else:
            self.counts_raw[f"{kind}_save_failed"] += 1
        return env

    def write_protocol_watch(self, kind, event, extra=None):
        """Small sidecar for rare/unknown protocol events; no UI semantics are imposed here."""
        try:
            event_room = room_id_of(event)
            row = {
                "t": now_iso(), "kind": kind, "collector_session_id": self.collector_session_id, "source": self.current_source(),
                "room_id": str(event_room) if event_room not in (None, "", 0) else (str(self.room_id) if self.room_id else None),
                "msg_id": msg_id_of(event),
                "event_class": event.__class__.__name__ if event is not None else None,
                "methods": protocol_methods(event),
                "hints": protocol_field_hints(event),
            }
            if isinstance(extra, dict):
                row["extracted"] = primitive(extra)
            if self.append_gzip_jsonl(self.protocol_watch_file, row, "protocol_watch"):
                self.counts_raw[f"{kind}_protocol_watch"] += 1
                return row
        except Exception as e:
            self.storage_errors["protocol_watch_write_failed"] += 1
            self.write_log(f"PROTOCOL WATCH ERROR: {e!r}")
        return None

    def _write_treasure_wire_watch(self, row):
        """Persist critical treasure protocol evidence independently of sampled RAW."""
        if RAW_MODE == "off":
            return False
        try:
            if self.treasure_wire_watch_file.exists() and self.treasure_wire_watch_file.stat().st_size >= TREASURE_WIRE_WATCH_MAX_BYTES:
                self.counts_raw["treasure_wire_watch_cap_skipped"] += 1
                return False
        except Exception:
            pass
        base = {
            "t": now_iso(),
            "collector_session_id": self.collector_session_id,
            "source": self.current_source(),
            "room_id": str(self.room_id) if self.room_id else None,
        }
        if isinstance(row, dict):
            base.update(primitive(row))
        ok = self.append_gzip_jsonl(self.treasure_wire_watch_file, base, "treasure_wire_watch")
        if ok:
            self.counts_raw["treasure_wire_watch"] += 1
        return ok

    def _ensure_treasure_watch_header(self):
        """Create the treasure sidecar even when no named treasure method is observed.

        v2.24.9 could truthfully capture zero candidates yet leave no file at all, which made
        a negative sample indistinguishable from a watcher that never ran.  v2.25.0 writes a
        single diagnostic start marker as soon as the first WebSocket batch reaches Collector.
        """
        if self._treasure_watch_initialized:
            return
        self._treasure_watch_initialized = True
        self._write_treasure_wire_watch({
            "kind": "capture_start",
            "note": "Treasure watcher active. Full wire/preparse evidence is captured while LIVE is active; after finalization v3.17.1 retains this targeted treasure sidecar and discards generic full raw by default.",
        })

    def _write_wire_messages(self, raw, messages):
        """Persist every unique inner Webcast payload before typed-event decoding.

        This is deliberately method-agnostic.  The payload bytes here are the exact bytes from
        ProtoMessageFetchResult.messages[*].payload; no generated TikTokLive event class has
        parsed them yet.  The separate vendored transport capture stores the complete WebSocket message payload
        one layer earlier as additional insurance against outer-protobuf schema drift.
        """
        if RAW_MODE == "off":
            return
        try:
            if self.wire_messages_file.exists() and self.wire_messages_file.stat().st_size >= WIRE_MESSAGE_CAPTURE_MAX_BYTES:
                self.counts_raw["wire_messages_cap_skipped"] += len(list(messages or []))
                return
        except Exception:
            pass

        cursor = self._ws_message_value(raw, "cursor", None)
        for message in list(messages or []):
            method = str(self._ws_message_value(message, "method", "") or "")
            msg_id = self._ws_message_value(message, "msg_id", None)
            payload = self._ws_message_value(message, "payload", b"") or b""
            if not isinstance(payload, (bytes, bytearray, memoryview)):
                try:
                    payload = bytes(payload)
                except Exception:
                    payload = b""
            payload = bytes(payload)
            sha = hashlib.sha256(payload).hexdigest() if payload else hashlib.sha256(b"").hexdigest()
            key = (method, str(msg_id or ""), sha)
            if key in self._wire_capture_seen_messages:
                continue
            self._wire_capture_seen_messages.add(key)
            if len(self._wire_capture_seen_messages) > 100000:
                self._wire_capture_seen_messages.clear()
                self._wire_capture_seen_messages.add(key)

            row = {
                "t": now_iso(),
                "collector_session_id": self.collector_session_id,
                "source": self.current_source(),
                "room_id": str(self.room_id) if self.room_id else None,
                "cursor": str(cursor) if cursor not in (None, "") else None,
                "method": method or None,
                "msg_id": str(msg_id) if msg_id not in (None, "", 0) else None,
                "payload_size_bytes": len(payload),
                "payload_sha256": sha,
                "payload_b64": base64.b64encode(payload).decode("ascii"),
            }
            # Use low compression for the always-on diagnostic stream; the payload is already
            # mostly protobuf and base64.  Open/close-per-row keeps a crash from losing the file.
            try:
                with gzip.open(self.wire_messages_file, "at", encoding="utf-8", compresslevel=1) as f:
                    f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                self.counts_raw["wire_message_captured"] += 1
                self.storage_errors["wire_messages_saved"] += 1
            except Exception as e:
                self.storage_errors["wire_messages_write_failed"] += 1
                self.write_log(f"WIRE MESSAGE CAPTURE ERROR: {e!r}")
                return

    @staticmethod
    def _ws_message_value(message, name, default=None):
        if isinstance(message, dict):
            return message.get(name, default)
        try:
            value = getattr(message, name)
            return default if value is None else value
        except Exception:
            return default

    def _ws_batch_key(self, raw, messages):
        cursor = self._ws_message_value(raw, "cursor", None)
        ids = []
        seq = list(messages or [])
        # Cursor is usually unique, but include every inner message identity as well so a
        # reused cursor or two similar batches can never suppress a new Envelope frame.
        for msg in seq:
            mid = self._ws_message_value(msg, "msg_id", None)
            method = self._ws_message_value(msg, "method", "")
            ids.append(f"{method}:{mid}")
        if cursor not in (None, "") or ids:
            material = f"{cursor or ''}|{len(seq)}|" + "|".join(ids)
            return "batch:" + hashlib.sha256(material.encode("utf-8", "ignore")).hexdigest()
        return None

    def _remember_treasure_wire_message(self, method, msg_id, payload):
        fp = hashlib.sha256(bytes(payload or b"")).hexdigest()[:24]
        key = (str(method or ""), str(msg_id or ""), fp)
        if key in self._treasure_wire_seen_messages:
            return False, fp
        self._treasure_wire_seen_messages.add(key)
        # Bound defensive state for extremely long-running Collector sessions.
        if len(self._treasure_wire_seen_messages) > 50000:
            self._treasure_wire_seen_messages.clear()
            self._treasure_wire_seen_messages.add(key)
        return True, fp

    def _correlate_envelope_amount(self, env, source_msg_id=None):
        """Preserve same-ID positive amount across lifecycle; never propagate conflicts."""
        now_mono = time.monotonic()
        env, action = forensic_correlate_envelope_amount_state(
            self._envelope_amount_state, env, source_msg_id=source_msg_id,
            observed_at=now_iso(), mono=now_mono,
        )
        if len(self._envelope_amount_state) > 5000:
            cutoff = now_mono - 7200.0
            self._envelope_amount_state = {k:v for k,v in self._envelope_amount_state.items() if float(v.get("mono") or 0) >= cutoff}
            if len(self._envelope_amount_state) > 5000:
                for old_key in list(self._envelope_amount_state)[:len(self._envelope_amount_state)-5000]:
                    self._envelope_amount_state.pop(old_key, None)
        if action == "correlated":
            self.counts_raw["treasure_amount_correlated_from_prior"] += 1
        elif action == "conflict":
            self.counts_raw["treasure_amount_local_conflict"] += 1
        elif action == "conflict_blocked":
            self.counts_raw["treasure_amount_correlation_blocked_conflict"] += 1
        return env

    def _update_treasure_diagnostics(self, envelope_id, snapshot):
        eid = str(envelope_id or "").strip()
        if not eid or not isinstance(snapshot, dict):
            return
        previous = self._treasure_diagnostics_by_id.get(eid) or {}
        history = list(previous.get("history") or [])[-5:]
        if previous.get("latest"):
            history.append(previous.get("latest"))
            history = history[-6:]
        self._treasure_diagnostics_by_id[eid] = {
            "envelope_id": eid, "latest": snapshot, "history": history, "updated_at": now_iso(),
        }
        try:
            tmp = self.treasure_diagnostics_file.with_suffix(self.treasure_diagnostics_file.suffix + ".tmp")
            tmp.write_text(json.dumps({
                "version": VERSION, "updated_at": now_iso(),
                "by_envelope_id": self._treasure_diagnostics_by_id,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.treasure_diagnostics_file)
        except Exception as exc:
            self.storage_errors["treasure_diagnostics_write_failed"] += 1
            self.write_log(f"TREASURE DIAGNOSTICS WRITE ERROR: {exc!r}")

    def _treasure_forensic_snapshot(self, *, trigger, envelope_id=None, trigger_msg_id=None, seconds=180.0):
        """Write a compact method census/reference snapshot around a treasure signal.

        Exact bytes already live in wire_messages/evidence, so this sidecar records hashes and
        method context instead of duplicating megabytes. This makes an upstream omission provable.
        """
        now_mono = time.monotonic()
        recent = []
        counts = Counter()
        for entry in self._portal_wire_ring:
            age = now_mono - float(entry.get("mono") or now_mono)
            if age < 0 or age > seconds:
                continue
            method = str(entry.get("method") or "(empty)")
            counts[method] += 1
            cls = classify_treasure_method(method)
            total_seen = int(self._wire_method_counts.get(method, 0))
            if cls.get("treasure_related") or total_seen <= 8:
                recent.append({
                    "seconds_before_trigger": round(age, 3),
                    "method": method,
                    "method_class": cls.get("class"),
                    "msg_id": entry.get("msg_id"),
                    "payload_size_bytes": entry.get("payload_size_bytes"),
                    "payload_sha256": entry.get("payload_sha256"),
                    "session_method_seen_count": total_seen,
                })
        recent.sort(key=lambda x: x.get("seconds_before_trigger", 0), reverse=True)
        # v3.13: inspect a tightly bounded recent window for exact 1000 values in any
        # protobuf method. These are diagnostic candidates only; never promote them to amount.
        milestone_candidates = []
        # Busy rooms can exceed 400 inner messages in 30 seconds. Scan a wider tail, but
        # prefilter exact wire/text encodings so the recursive protobuf walk stays cheap.
        target_prefilters = (b"\xe8\x07", b"1000")
        for entry in list(self._portal_wire_ring)[-2500:]:
            age = now_mono - float(entry.get("mono") or now_mono)
            if age < 0 or age > min(seconds, 30.0):
                continue
            payload = entry.get("payload") or b""
            if not payload or not any(tok in payload for tok in target_prefilters):
                continue
            probe = forensic_target_integer_hits(payload, targets=(1000,), max_depth=6, max_nodes=1200)
            if probe.get("hit_count"):
                milestone_candidates.append({
                    "seconds_before_trigger": round(age, 3),
                    "method": entry.get("method"),
                    "msg_id": entry.get("msg_id"),
                    "payload_size_bytes": entry.get("payload_size_bytes"),
                    "payload_sha256": entry.get("payload_sha256"),
                    "target_1000_hits": probe.get("hits"),
                })
                if len(milestone_candidates) >= 80:
                    break
        eid_marker = str(envelope_id or "").encode("utf-8", "ignore")
        for c in milestone_candidates:
            # Same-ID is stronger forensic context, but temporal-only candidates remain
            # candidates and are never promoted to amount.
            entry = next((x for x in self._portal_wire_ring
                          if str(x.get("msg_id") or "") == str(c.get("msg_id") or "")
                          and str(x.get("payload_sha256") or "") == str(c.get("payload_sha256") or "")), None)
            payload = (entry or {}).get("payload") or b""
            c["candidate_relation"] = "same_payload_exact_id" if (eid_marker and eid_marker in payload) else "temporal_only"
            c["method_class"] = classify_treasure_method(str(c.get("method") or "")).get("class")
        snapshot = {
            "kind": "treasure_forensic_snapshot",
            "captured_at": now_iso(),
            "trigger": trigger,
            "envelope_id": envelope_id,
            "trigger_msg_id": str(trigger_msg_id or "") or None,
            "window_seconds": seconds,
            "method_counts": dict(counts.most_common()),
            "rare_or_treasure_references": recent[-160:],
            "target_1000_candidate_count": len(milestone_candidates),
            "target_1000_candidates_last_30s": milestone_candidates,
            "note": "Exact-1000 hits may be temporally correlated even when a different method omits EnvelopeID. They remain diagnostic-only and are never promoted without mapped Envelope amount evidence.",
        }
        self._write_treasure_wire_watch(snapshot)
        self._update_treasure_diagnostics(envelope_id, snapshot)
        return snapshot

    def _remember_portal_wire_ring(self, messages):
        """Retain a short, bounded copy of raw inner websocket messages for Portal recovery."""
        now_mono = time.monotonic()
        now_text = now_iso()
        for message in list(messages or []):
            method = str(self._ws_message_value(message, "method", "") or "")
            self._wire_method_counts[method or "(empty)"] += 1
            self._wire_method_first_seen.setdefault(method or "(empty)", now_text)
            msg_id = self._ws_message_value(message, "msg_id", None)
            payload = self._ws_message_value(message, "payload", b"") or b""
            if not isinstance(payload, (bytes, bytearray, memoryview)):
                try:
                    payload = bytes(payload)
                except Exception:
                    payload = b""
            payload = bytes(payload)
            # Individual multi-megabyte blobs are not useful enough to jeopardise the GUI.
            # Keep metadata only for oversized frames; ordinary LIVE messages are far below this.
            stored = payload if len(payload) <= 2 * 1024 * 1024 else b""
            self._portal_wire_ring.append({
                "mono": now_mono, "t": now_text, "method": method,
                "msg_id": str(msg_id) if msg_id not in (None, "", 0) else None,
                "payload": stored, "payload_size_bytes": len(payload),
                "payload_sha256": hashlib.sha256(payload).hexdigest() if payload else None,
            })
            self._portal_wire_ring_bytes += len(stored)

        cutoff = now_mono - PORTAL_WIRE_RING_SECONDS
        while self._portal_wire_ring and (
            self._portal_wire_ring[0].get("mono", 0) < cutoff
            or self._portal_wire_ring_bytes > PORTAL_WIRE_RING_MAX_BYTES
            or len(self._portal_wire_ring) > PORTAL_WIRE_RING_MAX_MESSAGES
        ):
            old = self._portal_wire_ring.popleft()
            self._portal_wire_ring_bytes = max(0, self._portal_wire_ring_bytes - len(old.get("payload") or b""))

    def _portal_ring_matches(self, envelope_id, exclude_msg_id=None):
        eid = str(envelope_id or "").strip()
        if not eid:
            return []
        marker = eid.encode("utf-8", "ignore")
        now_mono = time.monotonic()
        out = []
        for entry in reversed(self._portal_wire_ring):
            if now_mono - float(entry.get("mono") or now_mono) > PORTAL_WIRE_RING_SECONDS:
                break
            if exclude_msg_id and str(entry.get("msg_id") or "") == str(exclude_msg_id):
                continue
            payload = entry.get("payload") or b""
            if not payload or marker not in payload:
                continue
            recovered = recover_portal_from_payload(payload, eid)
            out.append((entry, recovered))
        return out

    def _write_portal_recovery_clean(self, decoded_cleanup, source_entry, recovered):
        eid = str(decoded_cleanup.get("envelope_id") or recovered.get("envelope_id") or "")
        if not eid or eid in self._portal_recovered_ids:
            return None
        # Require an explicit positive monetary field. Never promote an ID-only context row.
        money = [
            _positive_int(recovered.get("total_spend_coins")),
            _positive_int(recovered.get("diamond_count")),
            _positive_int(recovered.get("treasure_pool_coins")),
        ]
        if not any(x is not None for x in money):
            return None

        env = dict(decoded_cleanup)
        for key, value in recovered.items():
            if value not in (None, "", 0, "0") or key in {"business_type", "business_kind"}:
                env[key] = value
        env["envelope_id"] = eid
        env["business_type"] = recovered.get("business_type") if recovered.get("business_type") not in (None, "") else 4
        env["business_kind"] = "portal"
        env["lifecycle"] = "sent"
        env["lifecycle_source"] = "cross_method_exact_id_recovery"
        env["delivery_state"] = "recovered_from_cross_method_payload"
        env["complete"] = True
        env["source_gap"] = False
        env["recovery_method"] = recovered.get("recovery_method")
        env["recovery_source_method"] = source_entry.get("method")
        env["recovery_source_msg_id"] = source_entry.get("msg_id")
        env["recovery_payload_sha256"] = source_entry.get("payload_sha256")

        user = None
        uid = env.get("sender_user_id")
        name = env.get("sender_name")
        if uid or name:
            user = {
                "user_id": str(uid) if uid not in (None, "", 0) else None,
                "sec_uid": None, "unique_id": None, "display_id": None,
                "nickname": str(name or uid), "verified": False,
                "user_level": None, "fan_club_name": None, "fan_club_level": None,
                "badges": [], "following_count": None, "follower_count": None,
                "follows_anchor": None, "mutual_following": None,
                "is_moderator": False, "is_subscriber": False, "is_gift_giver": None,
            }
        synthetic_mid = f"portal-recovery:{eid}:{str(source_entry.get('payload_sha256') or '')[:16]}"
        proxy = WireEnvelopeFallbackEvent(
            msg_id=synthetic_mid,
            room_id=env.get("room_id") or self.room_id,
            create_time=env.get("wire_common_create_time"),
        )
        rec = self.write_clean("treasure_box", proxy, {
            "type": "treasure_box",
            "event_subtype": "portal_cross_method_recovery",
            "source_msg_id": synthetic_mid,
            "user": user,
            "message": "Portal",
            "treasure_box": env,
            "envelope": env,
        })
        if rec:
            self._portal_recovered_ids.add(eid)
            self.counts_clean["portal_cross_method_recovered"] += 1
            self._write_treasure_wire_watch({
                "kind": "portal_cross_method_recovered",
                "envelope_id": eid,
                "source_method": source_entry.get("method"),
                "source_msg_id": source_entry.get("msg_id"),
                "payload_size_bytes": source_entry.get("payload_size_bytes"),
                "payload_sha256": source_entry.get("payload_sha256"),
                "recovered": recovered,
            })
            self.write_log(
                f"PORTAL RECOVERED envelope_id={eid} source={source_entry.get('method') or '-'} "
                f"total={env.get('total_spend_coins')} pool={env.get('treasure_pool_coins')} promotion={env.get('promotion_coins')}"
            )
        return rec

    async def _delayed_portal_cross_method_recovery(self, decoded_cleanup, source_msg_id):
        """Give surrounding websocket traffic time to arrive, then recover exact-ID Portal data."""
        try:
            await asyncio.sleep(1.25)
            eid = str(decoded_cleanup.get("envelope_id") or "")
            if not eid or eid in self._portal_recovered_ids:
                return
            matches = self._portal_ring_matches(eid, exclude_msg_id=source_msg_id)
            for entry, recovered in matches:
                if recovered:
                    rec = self._write_portal_recovery_clean(decoded_cleanup, entry, recovered)
                    if rec:
                        return
                # Exact same ID but no explicit monetary fields is still valuable evidence.
                self._write_treasure_wire_watch({
                    "kind": "portal_same_id_context",
                    "envelope_id": eid,
                    "source_method": entry.get("method"),
                    "source_msg_id": entry.get("msg_id"),
                    "payload_size_bytes": entry.get("payload_size_bytes"),
                    "payload_sha256": entry.get("payload_sha256"),
                    "payload_hex": (entry.get("payload") or b"").hex(),
                    "note": "Exact EnvelopeID found outside the cleanup frame, but no explicit recoverable coin fields were accepted.",
                })

            # A short future window catches result/banner messages emitted immediately after cleanup.
            await asyncio.sleep(3.0)
            if eid in self._portal_recovered_ids:
                return
            for entry, recovered in self._portal_ring_matches(eid, exclude_msg_id=source_msg_id):
                if recovered:
                    rec = self._write_portal_recovery_clean(decoded_cleanup, entry, recovered)
                    if rec:
                        return
            # v3.13: take a second snapshot after the short future window too. This catches
            # a 1000-related result/banner/method emitted just after the cleanup frame.
            self._treasure_forensic_snapshot(
                trigger="portal_cleanup_post_window_no_amount", envelope_id=eid,
                trigger_msg_id=source_msg_id, seconds=30.0,
            )
            # Do not pretend this is a completed Portal object. Persist a compact method census
            # so the next sample can tell whether another channel appeared near the orphan.
            now_mono = time.monotonic()
            method_counts = Counter()
            for entry in self._portal_wire_ring:
                age = now_mono - float(entry.get("mono") or now_mono)
                if 0 <= age <= 45.0:
                    method_counts[str(entry.get("method") or "(empty)")] += 1
            self._write_treasure_wire_watch({
                "kind": "portal_upstream_gap",
                "envelope_id": eid,
                "cleanup_msg_id": str(source_msg_id or "") or None,
                "method_counts_last_45s": dict(method_counts.most_common()),
                "note": "Portal cleanup arrived without any exact-ID payload carrying explicit monetary fields. Amount intentionally remains unknown.",
            })
            self.counts_raw["portal_upstream_gap"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.storage_errors["portal_cross_method_recovery_failed"] += 1
            self.write_log(f"PORTAL CROSS-METHOD RECOVERY ERROR: {exc!r}")

    async def _delayed_wire_envelope_fallback(self, decoded, source_msg_id):
        """Let the normal EnvelopeEvent win; rescue only if TikTokLive failed to parse it."""
        try:
            await asyncio.sleep(1.00)
            mid = str(source_msg_id or decoded.get("wire_common_msg_id") or "")
            eid = str(decoded.get("envelope_id") or "")
            if mid and (mid in self._parsed_envelope_msg_ids or mid in self.seen_msg_ids):
                self.counts_raw["treasure_wire_parser_ok"] += 1
                return

            # MsgID, not EnvelopeID, is the parser-success key. One EnvelopeID legitimately
            # spans sent/update/cleanup lifecycle messages. Rescue exact protocol cleanup rows
            # as unknown amount rather than silently dropping them; sent/update rows require a
            # positive protocol amount.
            try:
                amount = int(decoded.get("diamond_count") or 0)
            except Exception:
                amount = 0
            try:
                biz = int(decoded.get("business_type")) if decoded.get("business_type") not in (None, "") else None
            except Exception:
                biz = None
            lifecycle = str(decoded.get("lifecycle") or "unknown")
            if lifecycle == "cleanup":
                if not eid:
                    self.counts_raw["treasure_wire_not_promoted"] += 1
                    return
            elif amount <= 0:
                self.counts_raw["treasure_wire_not_promoted"] += 1
                return

            proxy = WireEnvelopeFallbackEvent(
                msg_id=mid or None,
                room_id=decoded.get("room_id") or self.room_id,
                create_time=decoded.get("wire_common_create_time"),
            )
            user = None
            uid = decoded.get("sender_user_id")
            name = decoded.get("sender_name")
            if uid or name:
                user = {
                    "user_id": str(uid) if uid not in (None, "", 0) else None,
                    "sec_uid": None, "unique_id": None, "display_id": None,
                    "nickname": str(name or uid), "verified": False,
                    "user_level": None, "fan_club_name": None, "fan_club_level": None,
                    "badges": [], "following_count": None, "follower_count": None,
                    "follows_anchor": None, "mutual_following": None,
                    "is_moderator": False, "is_subscriber": False, "is_gift_giver": None,
                }
            structured = {
                "type": "treasure_box",
                "event_subtype": "envelope_wire_fallback",
                "source_msg_id": mid or None,
                "user": user,
                "message": "宝箱",
                "treasure_box": decoded,
                "envelope": decoded,
            }
            rec = self.write_clean("treasure_box", proxy, structured)
            if rec:
                self.counts_clean["treasure_box_wire_fallback_rescued"] += 1
                self._write_treasure_wire_watch({
                    "kind": "envelope_rescued",
                    "method": "WebcastEnvelopeMessage",
                    "msg_id": mid or None,
                    "envelope_id": eid or None,
                    "amount": amount,
                    "business_type": biz,
                })
                self.write_log(
                    f"TREASURE WIRE RESCUE msg_id={mid or '-'} envelope_id={eid or '-'} amount={amount} business_type={biz}"
                )
                if self.should_print("treasure_box"):
                    self.print_live_record(rec)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.storage_errors["treasure_wire_fallback_failed"] += 1
            self.write_log(f"TREASURE WIRE FALLBACK ERROR: {e!r}")

    def inspect_treasure_websocket(self, event):
        """Inspect each raw websocket batch before TikTokLive protobuf decoding can drop it.

        TikTokLive 6.6.6 always emits WebsocketResponseEvent, but for a *known* method whose
        protobuf parse fails it emits no UnknownEvent. v2.24.2 only counted this wrapper, so
        the failing WebcastEnvelopeMessage payload vanished. v2.24.4 captures the raw frame,
        decodes only the stable Envelope wire fields, and schedules a delayed rescue row.
        """
        raw = safe_get(event, "raw", default=None)
        messages = self._ws_message_value(raw, "messages", []) or []
        batch_key = self._ws_batch_key(raw, messages)
        if batch_key:
            if batch_key in self._treasure_wire_seen_batches:
                return
            self._treasure_wire_seen_batches.add(batch_key)
            if len(self._treasure_wire_seen_batches) > 50000:
                self._treasure_wire_seen_batches.clear()
                self._treasure_wire_seen_batches.add(batch_key)

        # v2.25.0: prove that the watcher ran even when TikTok delivers no named treasure
        # method, and persist every exact inner payload before event-specific decoding/filtering.
        self._ensure_treasure_watch_header()
        self._write_wire_messages(raw, messages)

        # Retain the whole inner batch in a bounded in-memory ring before method-name
        # filtering. Portal recovery can therefore search unrelated wrappers.
        self._remember_portal_wire_ring(messages)

        for message in messages:
            method = str(self._ws_message_value(message, "method", "") or "")
            msg_id = self._ws_message_value(message, "msg_id", None)
            payload = self._ws_message_value(message, "payload", b"") or b""
            if not isinstance(payload, (bytes, bytearray, memoryview)):
                try:
                    payload = bytes(payload)
                except Exception:
                    payload = b""

            low = method.lower()

            # The pinned proto currently drops InRoomBanner field #2 (JSON). Keep only
            # treasure-marked banner JSON as exact diagnostics; never turn it into a box
            # row because banner updates repeat and their numeric fields are not box totals.
            if method == "WebcastInRoomBannerMessage":
                banner = decode_inroom_banner_wire(payload, outer_msg_id=msg_id)
                if banner and banner.get("strong_treasure_marker"):
                    fresh, _ = self._remember_treasure_wire_message(method, msg_id, payload)
                    if fresh:
                        self._write_treasure_wire_watch({
                            "kind": "treasure_banner_wire",
                            "method": method,
                            "msg_id": str(msg_id) if msg_id not in (None, "", 0) else None,
                            "payload_hex": bytes(payload).hex(),
                            "decoded": banner,
                            "note": "Diagnostic only; banner numeric values are never promoted as treasure totals.",
                        })
                        self.counts_raw["treasure_wire_banner_seen"] += 1
                continue

            method_class = classify_treasure_method(method)
            if method_class.get("class") == "gift_panel_catalog_update":
                # v3.10 field data contained many GiftPanelUpdate frames; public 7.x schemas
                # identify these as gift-panel/catalog updates, not treasure events. Count the
                # exclusion explicitly so future diagnosis cannot repeat that false lead.
                self.counts_raw["gift_panel_update_excluded_from_treasure"] += 1
                continue
            named_candidate = bool(method_class.get("treasure_related"))
            if not named_candidate:
                continue

            fresh, fp = self._remember_treasure_wire_message(method, msg_id, payload)
            if not fresh:
                continue

            if method == "WebcastEnvelopeMessage":
                decoded = decode_webcast_envelope_wire(payload, outer_msg_id=msg_id)
                row = {
                    "kind": "envelope_wire",
                    "method": method,
                    "msg_id": str(msg_id) if msg_id not in (None, "", 0) else None,
                    "payload_size_bytes": len(payload),
                    "payload_sha256": hashlib.sha256(bytes(payload)).hexdigest() if payload else None,
                    # Critical candidate only; retain exact bytes for later schema repair.
                    "payload_hex": bytes(payload).hex(),
                    "decoded": decoded,
                }
                self._write_treasure_wire_watch(row)
                self.counts_raw["treasure_wire_envelope_seen"] += 1
                if decoded:
                    decoded = self._correlate_envelope_amount(decoded, source_msg_id=msg_id)
                    try:
                        amount = int(decoded.get("diamond_count") or 0)
                    except Exception:
                        amount = 0
                    if amount > 0 and decoded.get("lifecycle") == "sent":
                        self._last_positive_wire_envelope_monotonic = time.monotonic()
                    if amount >= 1000 and decoded.get("payload_amount_present") is not False:
                        self._write_treasure_wire_watch({
                            "kind": "treasure_amount_milestone_confirmed",
                            "method": method,
                            "msg_id": str(msg_id) if msg_id not in (None, "", 0) else None,
                            "envelope_id": decoded.get("envelope_id"),
                            "amount": amount,
                            "amount_band": "exact_1000" if amount == 1000 else "over_1000",
                            "lifecycle": decoded.get("lifecycle"),
                            "display": decoded.get("display"),
                            "field_presence": decoded.get("field_presence"),
                            "source_observation": decoded.get("source_observation"),
                            "observation_delta": decoded.get("observation_delta"),
                            "note": "Confirmed mapped Envelope diamondCount milestone; safe to use as analytical treasure amount.",
                        })
                        self._treasure_forensic_snapshot(trigger="confirmed_amount_1000_plus", envelope_id=decoded.get("envelope_id"), trigger_msg_id=msg_id, seconds=30.0)
                        self.counts_raw["treasure_amount_1000_plus_confirmed"] += 1
                    task = asyncio.create_task(self._delayed_wire_envelope_fallback(decoded, msg_id))
                    self._treasure_fallback_tasks.add(task)
                    task.add_done_callback(self._treasure_fallback_tasks.discard)
                    # Portal cleanup-only frames are the failure observed on 2026-09-16.
                    # Search every recent raw method for the same EnvelopeID instead of
                    # assuming creation used a treasure-named method.
                    try:
                        biz = int(decoded.get("business_type")) if decoded.get("business_type") not in (None, "") else None
                    except Exception:
                        biz = None
                    if biz == 4 and decoded.get("lifecycle") == "cleanup" and int(decoded.get("diamond_count") or 0) <= 0:
                        self._treasure_forensic_snapshot(trigger="portal_cleanup_without_amount", envelope_id=decoded.get("envelope_id"), trigger_msg_id=msg_id)
                        ptask = asyncio.create_task(self._delayed_portal_cross_method_recovery(decoded, msg_id))
                        self._portal_probe_tasks.add(ptask)
                        ptask.add_done_callback(self._portal_probe_tasks.discard)
                else:
                    self.counts_raw["treasure_wire_envelope_decode_failed"] += 1
                continue

            if named_candidate:
                # Unknown/new treasure-named method: never fabricate an analytical row,
                # but preserve the exact payload so a future decoder can be written once.
                self._write_treasure_wire_watch({
                    "kind": "named_treasure_candidate",
                    "method": method,
                    "msg_id": str(msg_id) if msg_id not in (None, "", 0) else None,
                    "payload_size_bytes": len(payload),
                    "payload_sha256": hashlib.sha256(bytes(payload)).hexdigest() if payload else None,
                    "payload_hex": bytes(payload).hex(),
                    "texts": _wire_text_strings(payload, max_items=32, max_depth=5),
                    "forensic_profile": forensic_profile_payload(payload, max_depth=4, max_nodes=400),
                    "note": "Diagnostic only. Generic protobuf integers are never promoted as treasure amount.",
                })
                self.counts_raw["treasure_wire_named_candidate"] += 1
                continue

    def record_treasure_claim_signal(self, event, user, message):
        """Record viewer coin-claim text as evidence only; never infer the box's total amount."""
        text = unicodedata.normalize("NFKC", str(message or "")).strip()
        m = re.search(r"コインを\s*([0-9][0-9,]*)\s*枚?\s*ゲット", text)
        if not m:
            m = re.search(r"(?:got|received)\s*([0-9][0-9,]*)\s*coins?", text, re.I)
        if not m:
            return False
        try:
            claimed = int(m.group(1).replace(",", ""))
        except Exception:
            claimed = None
        recent_age = None
        if self._last_positive_wire_envelope_monotonic is not None:
            try:
                recent_age = max(0.0, time.monotonic() - self._last_positive_wire_envelope_monotonic)
            except Exception:
                recent_age = None
        self._write_treasure_wire_watch({
            "kind": "coin_claim_signal",
            "msg_id": msg_id_of(event),
            "claim_coins_received": claimed,
            "message": text,
            "user": user,
            "seconds_since_positive_envelope_wire": round(recent_age, 3) if recent_age is not None else None,
            "note": "Claim amount is the viewer's received coins, not the treasure-box total; no treasure row is fabricated from this signal.",
        })
        self.counts_raw["treasure_coin_claim_signal"] += 1
        # A claim with no recent positive Envelope frame is strong evidence that the
        # websocket source did not deliver a usable creation frame to this Collector.
        # Keep it diagnostic only: the viewer's received coins do NOT reveal box total.
        if recent_age is None or recent_age > 600:
            self.counts_raw["treasure_unmatched_claim_signal"] += 1
        return True

    def is_duplicate(self, kind, event, structured=None):
        # Connection lifecycle/status rows are collector-generated control events.
        # Repeated rows are meaningful (e.g. reconnect attempt 2, 3, 4) and must
        # never be collapsed by the generic no-msg-id fallback key.
        structured = structured or {}
        semantic_mid = structured.get("source_msg_id") if isinstance(structured, dict) else None
        mid = msg_id_of(event) or (str(semantic_mid) if semantic_mid not in (None, "") else None)
        if kind in {"connect", "disconnect", "status", "tt_system", "portal_result", "envelope"} and not mid:
            return False, None
        if mid:
            if mid in self.seen_msg_ids:
                return True, f"msg_id:{mid}"
            self.seen_msg_ids.add(mid)
            return False, None

        # Fallback only if TikTok did not provide msg_id.
        # This is intentionally conservative to avoid deleting real repeated gifts/comments.
        user = (structured or {}).get("user") or {}
        key = (
            kind,
            user.get("user_id"),
            user.get("unique_id"),
            (structured or {}).get("message"),
            json.dumps((structured or {}).get("gift"), ensure_ascii=False, sort_keys=True),
            create_time_of(event),
        )
        if key in self.seen_fallback:
            return True, "fallback_exact"
        self.seen_fallback.add(key)
        return False, None

    def write_clean(self, kind, event, structured):
        dup, reason = self.is_duplicate(kind, event, structured)
        if dup:
            self.counts_clean[f"{kind}_duplicate_dropped"] += 1
            return None

        captured = now_iso()
        event_room_id = room_id_of(event)
        rec = {
            "schema_version": SCHEMA_VERSION,
            "collector_version": VERSION,
            "collector_session_id": self.collector_session_id,
            "source": self.current_source(),
            "captured_at": captured,
            "target": self.target,
            # Prefer the room carried by the event itself; self.room_id is only fallback.
            # This prevents a stale/current connection room from overwriting event truth.
            "room_id": str(event_room_id) if event_room_id not in (None, "", 0) else (str(self.room_id) if self.room_id else None),
            "msg_id": msg_id_of(event) or (str(structured.get("source_msg_id")) if isinstance(structured, dict) and structured.get("source_msg_id") not in (None, "") else None),
            "create_time": create_time_of(event),
            "kind": kind,
            "structured": structured,
            "raw_event_class": event.__class__.__name__,
        }
        # Store the descriptive, self-contained analytical record itself. This deliberately
        # avoids opaque one-letter keys and external user/gift joins. Heavy protocol objects
        # remain in the separate selective RAW diagnostics layer.
        if not self.append_jsonl(self.clean_jsonl, rec, "clean"):
            self.counts_clean[f"{kind}_save_failed"] += 1
            return None
        self.counts_clean[kind] += 1
        self.structured.append(rec)
        return rec

    @staticmethod
    def _portal_candidate_from_record(rec):
        if not isinstance(rec, dict):
            return None
        st = rec.get("structured") if isinstance(rec.get("structured"), dict) else {}
        env = st.get("envelope") if isinstance(st.get("envelope"), dict) else st.get("treasure_box") if isinstance(st.get("treasure_box"), dict) else {}
        if str(env.get("business_kind") or "") != "portal":
            return None
        lifecycle = str(env.get("lifecycle") or "")
        if not lifecycle:
            lifecycle = envelope_lifecycle(env)
        if lifecycle != "sent":
            return None
        return {
            "envelope_id": str(env.get("envelope_id") or ""),
            "room_id": str(rec.get("room_id") or env.get("room_id") or ""),
            "sender_user_id": str(env.get("sender_user_id") or ""),
            "sender_name": str(env.get("sender_name") or ""),
            "unpack_at": env.get("unpack_at"),
            "captured_at": rec.get("captured_at"),
            "collector_session_id": rec.get("collector_session_id"),
            "business_type": env.get("business_type"),
            "treasure_pool_coins": env.get("treasure_pool_coins"),
            "promotion_coins": env.get("promotion_coins"),
            "total_spend_coins": env.get("total_spend_coins"),
        }

    def _recent_portal_candidates(self):
        out = []
        seen = set()
        for rec in self.structured:
            c = self._portal_candidate_from_record(rec)
            if c and c.get("envelope_id") and c["envelope_id"] not in seen:
                seen.add(c["envelope_id"]); out.append(c)
        # Cross-Collector-session recovery: inspect recent finalized/active sessions for the
        # same day. Portal results are rare, so this bounded scan avoids persistent shared
        # state and remains safe when multiple Collector processes run simultaneously.
        try:
            siblings = [x for x in self.session_dir.parent.iterdir() if x.is_dir() and x != self.session_dir]
            siblings.sort(key=lambda x: x.stat().st_mtime, reverse=True)
            for d in siblings[:24]:
                paths = [d / "events_clean.jsonl", d / "events_clean.jsonl.gz"]
                path = next((x for x in paths if x.exists()), None)
                if path is None:
                    continue
                opener = gzip.open if path.suffix == ".gz" else open
                try:
                    with opener(path, "rt", encoding="utf-8") as f:
                        for line in f:
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            c = self._portal_candidate_from_record(rec)
                            if c and c.get("envelope_id") and c["envelope_id"] not in seen:
                                seen.add(c["envelope_id"]); out.append(c)
                except Exception:
                    continue
        except Exception:
            pass
        return out

    def correlate_portal_result(self, payload_info):
        room = str(self.room_id or "")
        payload = payload_info.get("_payload_bytes") or b""
        texts = "\n".join(str(x) for x in (payload_info.get("texts") or []))
        now_epoch = now_dt().timestamp()
        best = None
        for c in self._recent_portal_candidates():
            if room and c.get("room_id") and str(c.get("room_id")) != room:
                continue
            score = 0.0
            uid = str(c.get("sender_user_id") or "")
            name = str(c.get("sender_name") or "")
            if uid and uid.encode("ascii", "ignore") in payload:
                score += 150.0
            if name and name in texts:
                score += 80.0
            try:
                unpack = float(c.get("unpack_at") or 0)
            except Exception:
                unpack = 0.0
            if unpack > 0:
                delta = abs(unpack - now_epoch)
                if delta <= 180:
                    score += 120.0 - delta / 3.0
                elif delta <= 900:
                    score += max(0.0, 40.0 - delta / 30.0)
                else:
                    score -= 50.0
            if score > 0 and (best is None or score > best[0]):
                best = (score, c)
        if best is None:
            return None, "unmatched"
        score, c = best
        method = "sender+unpack_at" if score >= 200 else "unpack_at" if score >= 70 else "best_effort"
        return dict(c), method

    def record_portal_result(self, event, raw_kind="portal_result"):
        info = portal_result_payload_info(event)
        matched, correlation = self.correlate_portal_result(info)
        clean_info = {k: v for k, v in info.items() if not k.startswith("_")}
        clean_info["correlation_method"] = correlation
        clean_info["matched_envelope_id"] = matched.get("envelope_id") if matched else None
        clean_info["matched_collector_session_id"] = matched.get("collector_session_id") if matched else None

        env = {
            "envelope_id": matched.get("envelope_id") if matched else None,
            "business_type": matched.get("business_type") if matched else 4,
            "business_kind": "portal",
            "lifecycle": "result",
            "lifecycle_source": "WebcastEnvelopePortalMessage",
            "room_id": matched.get("room_id") if matched else (str(self.room_id) if self.room_id else None),
            "sender_user_id": matched.get("sender_user_id") if matched else None,
            "sender_name": matched.get("sender_name") if matched else None,
            "treasure_pool_coins": matched.get("treasure_pool_coins") if matched else None,
            "promotion_coins": matched.get("promotion_coins") if matched else None,
            "total_spend_coins": matched.get("total_spend_coins") if matched else None,
            "result_message": clean_info.get("message") or "",
            "result_payload_fingerprint": clean_info.get("payload_fingerprint"),
            "correlation_method": correlation,
        }
        user = None
        if matched and (matched.get("sender_user_id") or matched.get("sender_name")):
            user = {
                "user_id": matched.get("sender_user_id") or None, "sec_uid": None,
                "unique_id": None, "display_id": None,
                "nickname": matched.get("sender_name") or matched.get("sender_user_id"),
                "verified": False, "user_level": None, "fan_club_name": None,
                "fan_club_level": None, "badges": [], "following_count": None,
                "follower_count": None, "follows_anchor": None, "mutual_following": None,
                "is_moderator": False, "is_subscriber": False, "is_gift_giver": None,
            }
        structured = {
            "type": "treasure_box",
            "event_subtype": "portal_result",
            "source_msg_id": clean_info.get("msg_id"),
            "user": user,
            "message": clean_info.get("message") or "Portal result",
            "treasure_box": env,
            "envelope": env,
            "portal_result": clean_info,
        }
        rec = self.write_clean("treasure_box", event, structured)
        if rec:
            self.counts_clean["portal_result_promoted"] += 1
        return rec

    def mode_name(self):
        return {
            0: tr("mode_default"),
            1: tr("mode_comment"),
            2: tr("mode_gift"),
            3: tr("mode_join"),
            4: tr("mode_like"),
            5: tr("mode_share_follow"),
            6: tr("mode_system"),
        }.get(self.display_mode, tr("mode_default"))

    def should_print(self, kind):
        if shadow_quiet_mode():
            return False
        if self.display_mode == 0:
            return kind in {"comment", "gift"}
        return {
            1: kind == "comment",
            2: kind == "gift",
            3: kind == "join",
            4: kind == "like",
            5: kind in {"share", "follow"},
            6: kind in {"connect", "disconnect", "status", "tt_system"},
        }.get(self.display_mode, True)

    def clear_console(self):
        try:
            os.system("cls")
        except Exception:
            print("\n" * 50)

    def elapsed_text(self):
        seconds = max(0, int((now_dt() - self.started).total_seconds()))
        h, rem = divmod(seconds, 3600)
        m, sec = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{sec:02d}"

    def rec_time(self, rec):
        value = rec.get("captured_at")
        if value:
            try:
                return datetime.fromisoformat(value).strftime("%H:%M:%S")
            except Exception:
                pass
        return "--:--:--"

    def cell_width(self, text):
        """
        Approximate text width for truncation/wrapping only.
        IMPORTANT: column starts themselves are NOT calculated from this value.
        All detailed pages use ANSI CHA absolute X coordinates, so an emoji-width
        mismatch in one field cannot push later fields sideways.
        """
        text = strip_ansi(text)
        total = 0
        for ch in str(text or ""):
            if ch in ("\ufe0f", "\ufe0e", "\u200d"):
                # variation selectors / ZWJ do not consume a standalone cell
                continue
            if unicodedata.combining(ch):
                continue
            eaw = unicodedata.east_asian_width(ch)
            if eaw in ("W", "F"):
                total += 2
                continue
            cp = ord(ch)
            if 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF:
                total += 2
            else:
                total += 1
        return total

    def fit_cell(self, text, width, ellipsis="…", safety=1):
        """
        Fit text inside its own logical column.
        `safety` leaves one terminal cell unused so ambiguous emoji width cannot
        visually collide with the next absolute column.
        """
        text = str(text or "")
        usable = max(1, width - max(0, safety))
        if self.cell_width(text) <= usable:
            return text

        out = ""
        used = 0
        reserve = self.cell_width(ellipsis)
        for ch in text:
            cw = self.cell_width(ch)
            if used + cw + reserve > usable:
                break
            out += ch
            used += cw
        return out + ellipsis

    def wrap_display(self, text, width):
        text = str(text or "")
        width = max(4, int(width))
        lines = []
        cur = ""
        used = 0

        for pi, part in enumerate(text.splitlines() or [""]):
            for ch in part:
                cw = max(0, self.cell_width(ch))
                if cur and used + cw > width:
                    lines.append(cur)
                    cur = ch
                    used = cw
                else:
                    cur += ch
                    used += cw
            if pi != len((text.splitlines() or [""])) - 1:
                lines.append(cur)
                cur = ""
                used = 0

        lines.append(cur)
        return lines or [""]

    def user_badge_text(self, user):
        if not isinstance(user, dict):
            return "-", "-"
        level = user.get("user_level")
        fan_level = user.get("fan_club_level")
        return (
            f"Lv{level}" if level not in (None, "") else "-",
            str(fan_level) if fan_level not in (None, "") else "-"
        )

    def record_visible_in_mode(self, rec):
        st = rec.get("structured") or {}
        typ = st.get("type")
        if self.display_mode == 0:
            return typ in {"comment", "gift"}
        if self.display_mode == 1:
            return typ == "comment"
        if self.display_mode == 2:
            return typ == "gift"
        if self.display_mode == 3:
            return typ == "join"
        if self.display_mode == 4:
            return typ == "like"
        if self.display_mode == 5:
            return typ in {"share", "follow"}
        if self.display_mode == 6:
            return typ in {"connect", "disconnect", "status", "tt_system"}
        return False

    def current_mode_records(self):
        return [r for r in self.structured if self.record_visible_in_mode(r)]

    # --------------------------------------------------------------
    # Absolute terminal columns
    # --------------------------------------------------------------
    def cha(self, column):
        """ANSI Cursor Horizontal Absolute (1-based)."""
        if VT_ENABLED:
            return f"\033[{max(1, int(column))}G"
        return ""

    def terminal_width(self):
        return max(90, shutil.get_terminal_size((150, 32)).columns)

    def terminal_rows(self):
        return max(20, shutil.get_terminal_size((150, 32)).lines)

    def viewport_height(self):
        # top dashboard 6-ish lines + header + status/footer/menu
        return max(5, self.terminal_rows() - 13)

    def schema_for_mode(self, mode=None):
        """
        Return logical columns with ABSOLUTE X positions.
        Later columns never depend on rendered width of earlier columns.
        """
        mode = self.display_mode if mode is None else mode
        term = self.terminal_width()

        if mode == 1:
            # No / time / user / Lv / Luminar / comment
            content_x = 70
            return {
                "no":      (1,  6),
                "time":    (9, 10),
                "user":    (21, 29),
                "lv":      (52, 7),
                "fan":     (61, 7),
                "content": (content_x, max(18, term - content_x)),
            }

        if mode == 2:
            # No / time / gift / qty / unit / total / sender
            sender_x = 93
            return {
                "no":     (1,  6),
                "time":   (9, 10),
                "gift":   (21, 31),
                "qty":    (54, 7),
                "unit":   (63, 10),
                "total":  (75, 15),
                "sender": (sender_x, max(16, term - sender_x)),
            }

        if mode == 3:
            return {
                "no":   (1,  6),
                "time": (9, 10),
                "user": (21, 35),
                "lv":   (58, 7),
                "fan":  (67, 8),
                "event":(77, max(15, term - 77)),
            }

        if mode == 4:
            return {
                "no":    (1,  6),
                "time":  (9, 10),
                "user":  (21, 35),
                "lv":    (58, 7),
                "fan":   (67, 8),
                "count": (77, 10),
                "total": (89, max(12, term - 89)),
            }

        if mode == 5:
            return {
                "no":    (1,  6),
                "time":  (9, 10),
                "user":  (21, 35),
                "lv":    (58, 7),
                "fan":   (67, 8),
                "event": (77, max(18, term - 77)),
            }

        # mode 6 system
        return {
            "no":    (1,  6),
            "time":  (9, 10),
            "event": (21, 18),
            "detail":(41, max(25, term - 41)),
        }

    def abs_row(self, pieces, schema):
        """
        Render [(field, text, color_code), ...] at absolute terminal X positions.
        On ANSI-capable Windows Terminal/CMD the start X of every field is fixed.
        """
        if VT_ENABLED:
            out = []
            for key, text, code in pieces:
                x, width = schema[key]
                clipped = self.fit_cell(text, width, safety=1)
                out.append(self.cha(x))
                out.append(color(clipped, code) if code else clipped)
            return "".join(out)

        # Plain-text fallback: pad from fixed starts.
        term = self.terminal_width()
        buf = [" "] * term
        for key, text, _ in pieces:
            x, width = schema[key]
            clipped = self.fit_cell(text, width, safety=1)
            # fallback is approximate for CJK, but still bounded
            start = max(0, x - 1)
            for i, ch in enumerate(clipped[:max(0, term-start)]):
                if start + i < term:
                    buf[start+i] = ch
        return "".join(buf).rstrip()

    def header_for_mode(self):
        m = self.display_mode
        sc = self.schema_for_mode(m)

        if m == 1:
            return self.abs_row([
                ("no", "No.", ANSI_CYAN),
                ("time", tr("col_time"), ANSI_CYAN),
                ("user", tr("col_user"), ANSI_CYAN),
                ("lv", "Lv", ANSI_CYAN),
                ("fan", "ルミナー", ANSI_CYAN),
                ("content", tr("col_content"), ANSI_CYAN),
            ], sc)

        if m == 2:
            return self.abs_row([
                ("no", "No.", ANSI_MAGENTA),
                ("time", tr("col_time"), ANSI_MAGENTA),
                ("gift", tr("col_gift"), ANSI_MAGENTA),
                ("qty", tr("col_qty"), ANSI_MAGENTA),
                ("unit", tr("col_unit"), ANSI_MAGENTA),
                ("total", tr("col_total"), ANSI_MAGENTA),
                ("sender", tr("col_sender"), ANSI_MAGENTA),
            ], sc)

        if m == 3:
            return self.abs_row([
                ("no", "No.", ANSI_GREEN),
                ("time", tr("col_time"), ANSI_GREEN),
                ("user", tr("col_user"), ANSI_GREEN),
                ("lv", "Lv", ANSI_GREEN),
                ("fan", "ルミナー", ANSI_GREEN),
                ("event", "状态" if CURRENT_LANG == "zh" else "状態", ANSI_GREEN),
            ], sc)

        if m == 4:
            return self.abs_row([
                ("no", "No.", ANSI_RED),
                ("time", tr("col_time"), ANSI_RED),
                ("user", tr("col_user"), ANSI_RED),
                ("lv", "Lv", ANSI_RED),
                ("fan", "ルミナー", ANSI_RED),
                ("count", "本次" if CURRENT_LANG == "zh" else "今回", ANSI_RED),
                ("total", "累计" if CURRENT_LANG == "zh" else "累計", ANSI_RED),
            ], sc)

        if m == 5:
            return self.abs_row([
                ("no", "No.", ANSI_CYAN),
                ("time", tr("col_time"), ANSI_CYAN),
                ("user", tr("col_user"), ANSI_CYAN),
                ("lv", "Lv", ANSI_CYAN),
                ("fan", "ルミナー", ANSI_CYAN),
                ("event", "事件" if CURRENT_LANG == "zh" else "イベント", ANSI_CYAN),
            ], sc)

        return self.abs_row([
            ("no", "No.", ANSI_YELLOW),
            ("time", tr("col_time"), ANSI_YELLOW),
            ("event", "事件" if CURRENT_LANG == "zh" else "イベント", ANSI_YELLOW),
            ("detail", "详情" if CURRENT_LANG == "zh" else "詳細", ANSI_YELLOW),
        ], sc)

    def lines_for_record(self, rec, index, mode=None):
        mode = self.display_mode if mode is None else mode
        st = rec.get("structured") or {}
        user = st.get("user") or {}
        nick = user.get("nickname") or "?"
        lv, fan = self.user_badge_text(user)
        t = self.rec_time(rec)
        num = f"#{index:03d}"
        sc = self.schema_for_mode(mode)

        if mode == 1:
            body = render_comment_message(st)
            content_x, content_w = sc["content"]
            wrapped = self.wrap_display(body, content_w - 1)

            first = self.abs_row([
                ("no", num, ANSI_BLUE),
                ("time", t, ANSI_CYAN),
                ("user", nick, ANSI_WHITE),
                ("lv", lv, ANSI_YELLOW),
                ("fan", fan, ANSI_MAGENTA),
                ("content", wrapped[0], ANSI_WHITE),
            ], sc)

            rest = []
            for line in wrapped[1:]:
                rest.append(self.abs_row([
                    ("content", line, ANSI_WHITE),
                ], sc))
            return [first] + rest

        if mode == 2:
            gift = st.get("gift") or {}
            name = gift.get("name") or "?"
            image_ok = bool(gift.get("image_url") or gift.get("icon_url"))
            name = f"{tr('gift_image_available') if image_ok else tr('gift_image_missing')} {name}"
            qty = gift.get("quantity") or 1
            unit = gift.get("diamond_count")

            if unit in (None, ""):
                unit_text = "-"
                total_text = "-"
                total_value = None
            else:
                unit_text = str(unit)
                try:
                    total_value = int(unit) * int(qty)
                    total_text = str(total_value)
                except Exception:
                    total_value = None
                    total_text = "-"

            # Implementable terminal styling only: no fake bitmap thumbnails.
            total_color = ANSI_MAGENTA
            if total_value is not None and total_value >= 1000:
                total_color = ANSI_BOLD + ANSI_RED
            elif total_value is not None and total_value >= 100:
                total_color = ANSI_BOLD + ANSI_YELLOW

            return [self.abs_row([
                ("no", num, ANSI_BLUE),
                ("time", t, ANSI_CYAN),
                ("gift", name, ANSI_MAGENTA),
                ("qty", f"x{qty}", ANSI_GREEN),
                ("unit", unit_text, ANSI_YELLOW),
                ("total", total_text, total_color),
                ("sender", nick, ANSI_WHITE),
            ], sc)]

        if mode == 3:
            return [self.abs_row([
                ("no", num, ANSI_BLUE),
                ("time", t, ANSI_CYAN),
                ("user", nick, ANSI_WHITE),
                ("lv", lv, ANSI_YELLOW),
                ("fan", fan, ANSI_MAGENTA),
                ("event", "进入直播间" if CURRENT_LANG == "zh" else "入室", ANSI_GREEN),
            ], sc)]

        if mode == 4:
            count = st.get("count")
            total = st.get("total")
            return [self.abs_row([
                ("no", num, ANSI_BLUE),
                ("time", t, ANSI_CYAN),
                ("user", nick, ANSI_WHITE),
                ("lv", lv, ANSI_YELLOW),
                ("fan", fan, ANSI_MAGENTA),
                ("count", str(count if count not in (None, "") else "-"), ANSI_GREEN),
                ("total", str(total if total not in (None, "") else "-"), ANSI_RED),
            ], sc)]

        if mode == 5:
            typ = st.get("type")
            event_text = (
                ("分享直播" if CURRENT_LANG == "zh" else "LIVEをシェア")
                if typ == "share"
                else ("关注主播" if CURRENT_LANG == "zh" else "フォロー")
            )
            return [self.abs_row([
                ("no", num, ANSI_BLUE),
                ("time", t, ANSI_CYAN),
                ("user", nick, ANSI_WHITE),
                ("lv", lv, ANSI_YELLOW),
                ("fan", fan, ANSI_MAGENTA),
                ("event", event_text, ANSI_CYAN),
            ], sc)]

        typ = st.get("type")
        if typ == "connect":
            event_text = "CONNECTED"
            detail = f"{self.target}  Room {self.room_id or '-'}"
        elif typ == "disconnect":
            event_text = "DISCONNECTED"
            detail = self.target
        elif typ in {"treasure_box", "envelope"}:
            box = st.get("envelope") or st.get("treasure_box") or {}
            event_text = "TREASURE BOX"
            parts = [nick]
            if box.get("envelope_id"): parts.append(f"id={box.get('envelope_id')}")
            if box.get("diamond_count") not in (None, ""): parts.append(f"diamonds={box.get('diamond_count')}")
            if box.get("people_count") not in (None, ""): parts.append(f"people={box.get('people_count')}")
            if box.get("unpack_at") not in (None, ""): parts.append(f"open={box.get('unpack_at')}")
            detail = "  ".join(str(x) for x in parts)
        else:
            event_text = str(typ or "SYSTEM").upper()
            detail = ""

        return [self.abs_row([
            ("no", num, ANSI_BLUE),
            ("time", t, ANSI_CYAN),
            ("event", event_text, ANSI_YELLOW),
            ("detail", detail, ANSI_WHITE),
        ], sc)]

    # --------------------------------------------------------------
    # Stable historical pages (oldest -> newest)
    # --------------------------------------------------------------
    def build_pages(self, mode=None):
        mode = self.display_mode if mode is None else mode
        records = [r for r in self.structured if self._record_visible_for_mode(r, mode)]
        max_lines = self.viewport_height()

        pages = []
        current = []
        used = 0

        for idx, rec in enumerate(records, 1):
            lines = self.lines_for_record(rec, idx, mode)
            need = max(1, len(lines))

            if current and used + need > max_lines:
                pages.append(current)
                current = []
                used = 0

            # A single extremely long comment gets clipped to viewport height.
            if need > max_lines:
                lines = lines[:max_lines]
                need = len(lines)

            current.append((idx, rec, lines))
            used += need

        if current or not pages:
            pages.append(current)

        return pages, records

    def _record_visible_for_mode(self, rec, mode):
        st = rec.get("structured") or {}
        typ = st.get("type")
        return {
            1: typ == "comment",
            2: typ == "gift",
            3: typ == "join",
            4: typ == "like",
            5: typ in {"share", "follow"},
            6: typ in {"connect", "disconnect", "status", "tt_system"},
        }.get(mode, False)

    def current_page(self):
        pages, records = self.build_pages(self.display_mode)
        last = max(0, len(pages) - 1)
        cursor = self.page_cursor.get(self.display_mode)

        if cursor is None:
            idx = last
        else:
            idx = max(0, min(int(cursor), last))
            self.page_cursor[self.display_mode] = idx

        return pages, records, idx

    def page_older(self):
        if self.display_mode not in range(1, 7):
            return
        pages, _, idx = self.current_page()
        if idx > 0:
            self.page_cursor[self.display_mode] = idx - 1
        else:
            self.page_cursor[self.display_mode] = 0
        self.redraw_fixed_viewport()

    def page_newer(self):
        if self.display_mode not in range(1, 7):
            return
        pages, _, idx = self.current_page()
        last = len(pages) - 1
        if idx < last:
            nxt = idx + 1
            if nxt >= last:
                self.page_cursor[self.display_mode] = None
                self.pending_new[self.display_mode] = 0
            else:
                self.page_cursor[self.display_mode] = nxt
        else:
            self.page_cursor[self.display_mode] = None
            self.pending_new[self.display_mode] = 0
        self.redraw_fixed_viewport()

    def page_oldest(self):
        if self.display_mode not in range(1, 7):
            return
        self.page_cursor[self.display_mode] = 0
        self.redraw_fixed_viewport()

    def page_latest(self):
        if self.display_mode not in range(1, 7):
            return
        self.page_cursor[self.display_mode] = None
        self.pending_new[self.display_mode] = 0
        self.redraw_fixed_viewport()

    def print_mode_header(self):
        c = self.counts_clean
        term = self.terminal_width()
        line = "─" * min(term - 1, 180)

        print(color(line, ANSI_GRAY))
        print(
            color(
                f"TikTok LIVE Collector v{VERSION}   "
                f"{self.mode_name()}   "
                f"{tr('header_room')} {self.target}   "
                f"Room {self.room_id or '-'}   "
                f"{tr('header_run')} {self.elapsed_text()}",
                ANSI_BOLD + ANSI_WHITE
            )
        )
        print(
            color(
                f"{tr('header_comment')} {c.get('comment',0):>5}   "
                f"{tr('header_gift')} {c.get('gift',0):>5}   "
                f"{tr('header_join')} {c.get('join',0):>5}   "
                f"{tr('header_like')} {c.get('like',0):>5}   "
                f"{tr('header_share')} {c.get('share',0):>5}   "
                f"{tr('header_follow')} {c.get('follow',0):>5}",
                ANSI_DIM + ANSI_CYAN
            )
        )
        print(color(line, ANSI_GRAY))

    def redraw_fixed_viewport(self):
        if self.display_mode not in range(1, 7):
            return

        self.clear_console()
        self.print_mode_header()
        print()
        print(color(self.header_for_mode(), ANSI_BOLD))
        print(color("─" * min(self.terminal_width() - 1, 180), ANSI_GRAY))

        pages, records, page_idx = self.current_page()
        page = pages[page_idx] if pages else []

        used = 0
        if not page:
            msg = "当前暂无数据" if CURRENT_LANG == "zh" else "現在データはありません"
            print(color(msg, ANSI_DIM + ANSI_GRAY))
            used = 1
        else:
            for _, _, lines in page:
                for line in lines:
                    print(line)
                    used += 1

        # Hold footer near bottom of visible terminal.
        for _ in range(max(0, self.viewport_height() - used)):
            print()

        total_pages = max(1, len(pages))
        display_page = page_idx + 1
        pending = int(self.pending_new.get(self.display_mode, 0))

        print(color("─" * min(self.terminal_width() - 1, 180), ANSI_GRAY))

        if CURRENT_LANG == "zh":
            status = (
                f"第 {display_page}/{total_pages} 页   "
                f"本页 {len(page)} 条   共 {len(records)} 条"
            )
            if pending:
                status += f"   新记录 +{pending}"
            print(status)
            print("A/J/←/PgUp 上一页   D/L/→/PgDn 下一页   G/Home 最早   E/End 最新")
        else:
            status = (
                f"{display_page}/{total_pages} ページ   "
                f"このページ {len(page)} 件   合計 {len(records)} 件"
            )
            if pending:
                status += f"   新着 +{pending}"
            print(status)
            print("A/J/←/PgUp 前ページ   D/L/→/PgDn 次ページ   G/Home 最初   E/End 最新")

        self.print_menu()

    def format_record_for_console(self, rec, detailed=None, index=None):
        """
        Mode 0 compact stream. Detailed modes 1..6 use fixed absolute layout.
        """
        st = rec.get("structured") or {}
        typ = st.get("type")
        user = st.get("user") or {}
        nick = user.get("nickname") or "?"
        t = self.rec_time(rec)

        if typ == "comment":
            return f"[{t}] [COMMENT] {nick}: {render_comment_message(st)}"
        if typ == "gift":
            gift = st.get("gift") or {}
            return f"[{t}] [GIFT]    {nick}: {gift.get('name') or '?'} x{gift.get('quantity') or 1}"
        if typ == "join":
            return f"[{t}] [JOIN]    {nick}"
        if typ == "like":
            return f"[{t}] [LIKE]    {nick}: +{st.get('count')}"
        if typ == "share":
            return f"[{t}] [SHARE]   {nick}"
        if typ == "follow":
            return f"[{t}] [FOLLOW]  {nick}"
        if typ in {"treasure_box", "envelope"}:
            box = st.get("envelope") or st.get("treasure_box") or {}
            dia = box.get("diamond_count")
            ppl = box.get("people_count")
            extra = []
            if dia not in (None, ""): extra.append(f"diamonds={dia}")
            if ppl not in (None, ""): extra.append(f"people={ppl}")
            return f"[{t}] [TREASURE] {nick}" + ((": " + " ".join(extra)) if extra else "")
        if typ == "connect":
            return f"[{t}] [SYSTEM]  CONNECTED {self.target}"
        if typ == "disconnect":
            return f"[{t}] [SYSTEM]  DISCONNECTED"
        return None

    def replay_current_mode(self):
        if shadow_quiet_mode():
            return
        if self.display_mode in range(1, 7):
            self.redraw_fixed_viewport()
            return

        # Mode 0 remains a compact scrolling event stream.
        self.clear_console()
        print("=" * 72)
        print(f"TikTok LIVE Collector v{VERSION}")
        print(f"{tr('header_room')}: {self.target}")
        print(f"Room: {self.room_id or '-'}")
        print("=" * 72)

        shown = 0
        for rec in self.structured:
            st = rec.get("structured") or {}
            if st.get("type") not in {"comment", "gift"}:
                continue
            line = self.format_record_for_console(rec, detailed=False)
            if line:
                print(line)
                shown += 1

        if shown == 0:
            print(
                "[当前暂无评论 / 礼物数据]"
                if CURRENT_LANG == "zh"
                else "[コメント / ギフトデータはまだありません]"
            )

        print("-" * 72)
        self.print_menu()

    def set_display_mode(self, mode):
        if mode not in range(0, 7):
            return
        self.display_mode = mode
        if mode in range(1, 7):
            # Enter each category at newest page.
            self.page_cursor[mode] = None
            self.pending_new[mode] = 0
        self.replay_current_mode()

    def print_live_record(self, rec):
        """
        UI failures never affect collection.
        """
        if shadow_quiet_mode():
            return
        if not rec:
            return

        st = rec.get("structured") or {}
        typ = st.get("type")

        # Mode 0 is a compact stream of comment + gift only.
        if self.display_mode == 0:
            if typ not in {"comment", "gift"}:
                return
            try:
                line = self.format_record_for_console(rec, detailed=False)
            except Exception as e:
                self.write_log(f"DISPLAY FALLBACK: {e}")
                line = f"[{self.rec_time(rec)}] [{str(typ).upper()}]"
            if line:
                print(line, flush=True)
            return

        # Categorized pages.
        if not self._record_visible_for_mode(rec, self.display_mode):
            return

        # If user is reading history, do not pull them back to newest.
        if self.page_cursor.get(self.display_mode) is not None:
            self.pending_new[self.display_mode] += 1

        try:
            self.redraw_fixed_viewport()
        except Exception as e:
            self.write_log(f"FIXED VIEWPORT DISPLAY FALLBACK: {e}")
            user = st.get("user") or {}
            print(
                f"[{self.rec_time(rec)}] [{str(typ).upper()}] {user.get('nickname') or '?'}",
                flush=True
            )

    def print_menu(self):
        print(tr("menu"), flush=True)
        print(tr("menu_desc"), flush=True)

    def build_client(self):
        self.client = self.transport.create_client(self.target)
        self.setup()
        return self.client

    def setup(self):
        # Universal integrity counter. No redundant per-event ALL file is written in v2.17.0;
        # compact analytical events are the primary dataset and RAW is selective diagnostics.
        if WebsocketResponseEvent is not None:
            @self.client.on(WebsocketResponseEvent)
            async def on_any_event(event):
                self.write_all(event)
                # Inspect the raw outer batch once, before TikTokLive's generated protobuf
                # layer can turn a known-but-broken Envelope payload into a count-only event.
                try:
                    self.inspect_treasure_websocket(event)
                except Exception as e:
                    self.storage_errors["treasure_wire_inspect_failed"] += 1
                    self.write_log(f"TREASURE WIRE INSPECT ERROR: {e!r}")

        @self.client.on(ConnectEvent)
        async def on_connect(event):
            self.room_id = safe_get(self.client, "room_id")
            self._register_room_connection(self.room_id)
            recovered_downtime = None
            if self.reconnect_started_at is not None:
                try:
                    recovered_downtime = max(0.0, (now_dt() - self.reconnect_started_at).total_seconds())
                    self.total_downtime_seconds += recovered_downtime
                except Exception:
                    recovered_downtime = None
            self.reconnect_started_at = None
            self.reconnect_attempt = 0
            self.last_connected_at = now_dt()
            self.connection_state = "running"
            self.transport.connected()
            # The evidence-only anonymous shadow does not need its own gift catalog;
            # skipping this duplicate HTTP fetch lowers startup pressure and keeps the
            # shadow focused on raw protocol evidence. Production collectors still index it.
            if str(os.environ.get("TLC_SHADOW_MODE") or "").strip().lower() not in {"1", "true", "yes", "on"}:
                self.refresh_gift_catalog(save=True)
            self.write_raw("connect", event)
            self.write_clean("connect", event, {
                "type": "connect",
                "unique_id": safe_get(event, "unique_id", default=self.target),
                "room_id": str(self.room_id) if self.room_id else None,
            })
            if recovered_downtime is not None:
                self._status_event(
                    "reconnected",
                    downtime_seconds=round(recovered_downtime, 3),
                    disconnect_count=self.disconnect_count,
                )
                self.write_log(
                    f"RECONNECTED downtime={recovered_downtime:.3f}s "
                    f"disconnect_count={self.disconnect_count}"
                )
            self.write_log(f"CONNECTED {self.target} room={self.room_id}")
            # v2.26.3: allow the GUI supervisor to start the anonymous shadow only
            # after the production route has a real room_id and a live WS connection.
            # The callback is best-effort and must never affect production collection.
            cb = getattr(self, "on_connected_callback", None)
            if callable(cb):
                try:
                    cb(self.room_id)
                except Exception as e:
                    self.write_log(f"CONNECTED CALLBACK ERROR: {type(e).__name__}")
            self.replay_current_mode()

        @self.client.on(DisconnectEvent)
        async def on_disconnect(event):
            self.write_raw("disconnect", event)
            self.write_clean("disconnect", event, {"type": "disconnect", "room_id": str(self.room_id) if self.room_id else None})
            self._close_room_connection("manual_stop" if self.stop_requested else "DisconnectEvent")
            if self.stop_requested:
                self.connection_state = "stopping"
                phase = "manual_stop"
            else:
                self._begin_reconnect("DisconnectEvent")
                phase = "unexpected_disconnect"
            self._status_event(
                phase,
                reason=self.last_disconnect_reason or "DisconnectEvent",
                disconnect_count=self.disconnect_count,
            )
            self.write_log(f"DISCONNECTED phase={phase}")

        @self.client.on(CommentEvent)
        async def on_comment(event):
            self.write_raw("comment", event)

            user = user_info(safe_get(event, "user"))
            original_text = safe_get(event, "content", "comment", "text", default="") or ""
            language = safe_get(event, "content_language", default=None)
            emotes = extract_emotes(event)

            contains_object_marker = "\ufffc" in original_text or "\ufffd" in original_text
            unrecognized_emote = bool(contains_object_marker or (not original_text.strip() and bool(emotes)))

            s = {
                "type": "comment",
                "event_subtype": "comment",
                "user": user,
                "message": original_text,
                "original_message": original_text,
                "language": language,
                "emotes": emotes,
                "content_kind": "emote" if emotes else ("unrecognized_emote" if unrecognized_emote else "text"),
                "unrecognized_emote": unrecognized_emote and not bool(emotes),
            }

            rec = self.write_clean("comment", event, s)
            self.record_treasure_claim_signal(event, user, original_text)
            if rec and self.should_print("comment"):
                self.print_live_record(rec)

        if EmoteChatEvent is not None:
            @self.client.on(EmoteChatEvent)
            async def on_emote_chat(event):
                self.write_raw("emote_chat", event)
                user = user_info(safe_get(event, "user"))
                emotes = extract_emotes(event)
                s = {
                    # Display/API compatibility: it is chat content, while subtype preserves source event.
                    "type": "comment",
                    "event_subtype": "emote_chat",
                    "user": user,
                    "message": "",
                    "original_message": "",
                    "language": None,
                    "emotes": emotes,
                    "content_kind": "emote",
                    "unrecognized_emote": False if emotes else True,
                }
                rec = self.write_clean("emote_chat", event, s)
                if rec and self.should_print("comment"):
                    self.print_live_record(rec)

        @self.client.on(GiftEvent)
        async def on_gift(event):
            # RAW diagnostics are selective/compressed by default; clean final gifts remain complete
            self.write_raw("gift_event", event)

            gift = safe_get(event, "gift")
            user = user_info(safe_get(event, "user"))
            gift_type = safe_get(gift, "type")
            repeat_count = safe_get(event, "repeat_count", default=1) or 1
            streaking = bool(safe_get(event, "streaking", default=False))

            # For streakable gifts, only emit final structured gift.
            # Intermediate streak states are counted; diagnostic RAW follows the configured sampling policy.
            should_emit = (gift_type != 1) or (not streaking)
            if not should_emit:
                self.counts_clean["gift_streak_intermediate_skipped"] += 1
                self.counts_clean["human_hidden_gift_streak_intermediate_raw_preserved"] += 1
                return

            gift_id = str(safe_get(gift, "id", "gift_id", default="") or "") or None
            event_name = safe_get(gift, "name")
            catalog = self.gift_catalog_entry(gift_id) or {}
            catalog_name = catalog.get("catalog_name")
            name_ref = extract_gift_name_reference(event, gift_id)
            display_name = name_ref.get("display_name")
            name_en = None
            if isinstance(event_name, str) and event_name.strip() and not _contains_japanese(event_name):
                name_en = event_name.strip()
            elif isinstance(display_name, str) and display_name.strip() and not _contains_japanese(display_name):
                name_en = display_name.strip()
            elif isinstance(catalog_name, str) and catalog_name.strip() and not _contains_japanese(catalog_name):
                name_en = catalog_name.strip()

            # v2.15.0: scan the complete realtime event for Japanese audience/sender/tray text.
            nick=(user or {}).get("nickname") if isinstance(user,dict) else None
            event_ja = extract_japanese_gift_name_from_event(event, gift_id, user_nickname=nick)
            name_ja = None
            name_ja_source = None
            if _contains_japanese(event_ja.get("name_ja")):
                name_ja = str(event_ja.get("name_ja")).strip()
                name_ja_source = "realtime_event_ja"
                self.remember_gift_ja(gift_id, name_en or catalog_name or event_name, name_ja, source=event_ja.get("source_path"))
            elif catalog.get("name_ja"):
                name_ja = catalog.get("name_ja")
                name_ja_source = "gift_catalog_ja"
            elif _contains_japanese(display_name):
                name_ja = str(display_name).strip()
                name_ja_source = "display_text_ja"
            elif _contains_japanese(event_name):
                name_ja = str(event_name).strip()
                name_ja_source = "gift_event_ja"
            else:
                known_ja, known_source = self.known_gift_ja(gift_id, name_en or catalog_name or event_name)
                if known_ja:
                    name_ja = known_ja
                    name_ja_source = known_source

            event_images = gift_image_info(gift)
            event_image_urls = all_image_urls(gift)
            image_url = event_images.get("image_url") or catalog.get("image_url")
            icon_url = event_images.get("icon_url") or catalog.get("image_url")
            merged_image_urls = []
            seen_urls = set()
            for u in event_image_urls + (catalog.get("image_urls") or []):
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    merged_image_urls.append(u)

            event_diamonds = safe_get(gift, "diamond_count", "diamond")
            diamond_count = event_diamonds if event_diamonds not in (None, "") else catalog.get("diamond_count")
            if name_ja:
                name_source = name_ja_source or "ja_name"
            elif catalog_name:
                name_source = "gift_catalog_default"
            elif display_name:
                name_source = "display_text_default"
            else:
                name_source = "gift_event"

            s = {
                "type": "gift",
                "user": user,
                "gift": {
                    "gift_id": gift_id,
                    # Backward compatibility: name remains TikTok's GiftEvent name.
                    "name": event_name,
                    "name_en": name_en,
                    "name_ja": name_ja,
                    "catalog_name": catalog_name,
                    "display_name": display_name,
                    "localization_key": name_ref.get("localization_key"),
                    "name_source": name_source,
                    "name_ja_event_path": event_ja.get("source_path"),
                    "name_ja_event_text": event_ja.get("source_text") if name_source == "realtime_event_ja" else None,
                    "type": gift_type,
                    "quantity": int(repeat_count),
                    "diamond_count": diamond_count,
                    "icon_url": icon_url,
                    "image_url": image_url,
                    "image_urls": merged_image_urls,
                    "catalog_path": catalog.get("catalog_path"),
                },
            }

            rec = self.write_clean("gift", event, s)
            if rec and self.should_print("gift"):
                self.print_live_record(rec)

        if EnvelopeEvent is not None:
            @self.client.on(EnvelopeEvent)
            async def on_envelope(event):
                # Schema 3.4 models TikTok EnvelopeEvent as an envelope family rather than
                # forcing Portal and normal treasure boxes into one treasure_box semantic.
                # Mark this message before writing CLEAN so the delayed raw-wire insurance
                # path knows the normal parser succeeded and must not create a second row.
                parsed_mid = msg_id_of(event)
                if parsed_mid:
                    self._parsed_envelope_msg_ids.add(str(parsed_mid))
                    if len(self._parsed_envelope_msg_ids) > 50000:
                        self._parsed_envelope_msg_ids.clear()
                        self._parsed_envelope_msg_ids.add(str(parsed_mid))
                self.write_raw("envelope", event)
                env = envelope_info(event)
                if env.get("envelope_id"):
                    self._parsed_envelope_ids.add(str(env.get("envelope_id")))
                    if len(self._parsed_envelope_ids) > 50000:
                        keep_eid = str(env.get("envelope_id"))
                        self._parsed_envelope_ids.clear()
                        self._parsed_envelope_ids.add(keep_eid)
                env["lifecycle"] = envelope_lifecycle(env)
                env["lifecycle_source"] = "display"
                env = self._correlate_envelope_amount(env, source_msg_id=parsed_mid)
                try:
                    _biz = int(env.get("business_type")) if env.get("business_type") not in (None, "") else None
                except Exception:
                    _biz = None
                _has_money = any(_positive_int(env.get(k)) is not None for k in ("total_spend_coins", "diamond_count", "treasure_pool_coins"))
                if _biz == 4 and env.get("lifecycle") == "cleanup" and not _has_money:
                    env["delivery_state"] = "upstream_cleanup_only"
                    env["complete"] = False
                    env["source_gap"] = True
                    env["incomplete_reason"] = "Portal cleanup arrived without a delivered creation payload carrying amount fields"
                    self._treasure_forensic_snapshot(trigger="parsed_portal_cleanup_without_amount", envelope_id=env.get("envelope_id"), trigger_msg_id=parsed_mid)
                elif env.get("delivery_state") != "cleanup_correlated_to_prior_creation":
                    env["delivery_state"] = "normal"
                    env["complete"] = True
                    env["source_gap"] = False
                self.write_protocol_watch("envelope", event, env)
                user = envelope_sender_info(event)
                label = "Portal" if env.get("business_kind") == "portal" else "宝箱"
                # v2.24.1 hotfix: restore the legacy treasure_box clean semantic used by
                # the proven treasure dashboard/counting path, while retaining the full
                # Schema 3.4 envelope object for newer lifecycle/Portal fields.
                rec = self.write_clean("treasure_box", event, {
                    "type": "treasure_box",
                    "event_subtype": "envelope",
                    "user": user,
                    "message": label,
                    "treasure_box": env,
                    "envelope": env,
                })
                if rec and self.should_print("treasure_box"):
                    self.print_live_record(rec)

        @self.client.on(JoinEvent)
        async def on_join(event):
            self.write_raw("join", event)
            u = user_info(safe_get(event, "user"))
            rec = self.write_clean("join", event, {
                "type": "join",
                "user": u,
            })
            if rec and self.should_print("join"):
                self.print_live_record(rec)

        @self.client.on(LikeEvent)
        async def on_like(event):
            self.write_raw("like", event)
            u = user_info(safe_get(event, "user"))
            cnt = safe_get(event, "count")
            total = safe_get(event, "total", "total_likes")
            rec = self.write_clean("like", event, {
                "type": "like",
                "user": u,
                "count": cnt,
                "total": total,
            })
            if rec and self.should_print("like"):
                self.print_live_record(rec)

        @self.client.on(ShareEvent)
        async def on_share(event):
            self.write_raw("share", event)
            u = user_info(safe_get(event, "user"))
            rec = self.write_clean("share", event, {
                "type": "share",
                "user": u,
            })
            if rec and self.should_print("share"):
                self.print_live_record(rec)

        @self.client.on(FollowEvent)
        async def on_follow(event):
            self.write_raw("follow", event)
            u = user_info(safe_get(event, "user"))
            rec = self.write_clean("follow", event, {
                "type": "follow",
                "user": u,
            })
            if rec and self.should_print("follow"):
                self.print_live_record(rec)

        # TikTok-originated room/system notices (not Collector connection status).
        # The available class set depends on the installed TikTokLive version; registration
        # is dynamic so this build remains compatible with the existing 6.x runtime and can
        # consume richer 7.x classes without changing the collection architecture.
        _system_classes = []
        for _cls in (RoomEvent, SystemEvent, NoticeEvent, RoomNotifyEvent, InRoomBannerEvent, BottomEvent, ToastEvent, PerceptionEvent, GuideEvent):
            if _cls is not None and _cls not in _system_classes:
                _system_classes.append(_cls)
        for _event_cls in _system_classes:
            async def _on_tt_system(event, _event_name=_event_cls.__name__):
                self.write_raw("tt_system", event)
                info = tiktok_system_info(event)
                info["event_subtype"] = _event_name
                self.write_protocol_watch("tt_system", event, info)
                if info.get("decoded"):
                    rec = self.write_clean("tt_system", event, {
                        "type": "tt_system",
                        "event_subtype": _event_name,
                        "message": info.get("message") or "",
                        "system": info,
                    })
                    if rec and self.should_print("tt_system"):
                        self.print_live_record(rec)
                else:
                    # Recognized protocol class but no stable human/business semantics yet.
                    # Keep it in RAW/protocol_watch instead of inflating analytical CLEAN.
                    self.counts_clean["tt_system_raw_only"] += 1
            self.client.on(_event_cls)(_on_tt_system)

        # Newer TikTokLive builds expose Portal result as a dedicated event.
        if EnvelopePortalEvent is not None:
            @self.client.on(EnvelopePortalEvent)
            async def on_portal_result(event):
                self.write_raw("portal_result", event)
                info = portal_result_payload_info(event)
                self.write_protocol_watch("portal_result", event, {k:v for k,v in info.items() if not k.startswith("_")})
                self.record_portal_result(event, raw_kind="portal_result")

        @self.client.on(UnknownEvent)
        async def on_unknown(event):
            self.write_raw("unknown", event)
            methods = protocol_methods(event)
            semantic_methods = []
            for m in methods:
                text = str(m or "")
                if text.startswith("Webcast"):
                    semantic_methods.append(text)
                    self.unknown_method_counts[text] += 1
            if any("EnvelopePortal" in x for x in semantic_methods):
                info = portal_result_payload_info(event)
                self.write_protocol_watch("portal_result", event, {k:v for k,v in info.items() if not k.startswith("_")})
                self.record_portal_result(event, raw_kind="unknown")
                self.counts_clean["unknown_promoted_to_envelope"] += 1
                return
            self.write_protocol_watch("unknown", event, {"protocol_methods": methods})
            # Unknown has no clean business representation; diagnostic RAW keeps a bounded sample.
            self.counts_clean["unknown_raw_only"] += 1

    def human_completeness_summary(self):
        lines = []
        if WebsocketResponseEvent is not None:
            r = self.counts_all.get("received", 0)
            sv = self.counts_all.get("counted", 0)
            if r == sv:
                lines.append(f"[完整性] 全事件入口收到 {r}，完整计数 {sv}。")
            else:
                lines.append(f"[警告] 全事件入口收到 {r}，完整计数 {sv}，差 {r-sv} 条。请检查 collector.log。")
        else:
            lines.append("[提示] 当前 TikTokLive 没有 WebsocketResponseEvent；已知事件仍按原方式保存。")

        hidden = self.counts_clean.get("human_hidden_gift_streak_intermediate_raw_preserved", 0)
        dup = sum(v for k, v in self.counts_clean.items() if k.endswith("_duplicate_dropped"))
        if hidden:
            lines.append(f"[人看层] 少显示 {hidden} 条礼物连击中间状态；压缩 RAW 诊断层按采样策略保留。")
        if dup:
            lines.append(f"[结构化层] {dup} 条相同 msg_id/保守重复未进入 CLEAN；压缩 RAW 诊断层按采样策略保留。")
        rescued = self.counts_clean.get("treasure_box_wire_fallback_rescued", 0)
        if rescued:
            lines.append(f"[宝箱保险] {rescued} 条 WebcastEnvelopeMessage 由原始 wire 兜底恢复进入 CLEAN。")
        failures = sum(v for k, v in self.storage_errors.items() if k.endswith("_write_failed"))
        if failures:
            lines.append(f"[严重] 发生 {failures} 次文件写入失败，详情见 collector.log。")
        parser_failures = sum(PARSER_EVENT_COUNTS.values())
        if parser_failures:
            lines.append(
                f"[解析提示] TikTokLive 报告 {parser_failures} 条解析失败；"
                "这些事件可能无法进入结构化层，详情见 logs\\parser_errors.log。"
            )
        return lines

    def _write_machine_schema(self):
        schema = {
            "schema_version": SCHEMA_VERSION,
            "collector_version": VERSION,
            "primary_event_file": "events_clean.jsonl.gz",
            "record_is_self_contained": True,
            "external_join_required": False,
            "description": "Schema 4.0 keeps source provenance explicit and adds a v3 canonical multi-source layer in session.db. Per-source CLEAN remains durable evidence; undecoded protocol traffic stays in diagnostics.",
            "event_top_level": [
                "schema_version", "collector_version", "collector_session_id", "source", "captured_at",
                "target", "room_id", "msg_id", "create_time", "kind", "structured", "raw_event_class"
            ],
            "session_model": {
                "collector_session_id": "One Collector run/session directory. It may include multiple TikTok room_ids.",
                "room_id": "TikTok room attached to each event. One room may span multiple Collector sessions.",
                "relationship": "collector_session <-> room is many-to-many across stored history",
                "session_summary_fields": ["room_id", "primary_room_id", "room_ids", "rooms", "room_connection_segments"],
            },
            "user_dimensions": [
                "user_id", "sec_uid", "unique_id", "display_id", "nickname", "verified",
                "user_level", "fan_club_name", "fan_club_level", "badges",
                "following_count", "follower_count", "follows_anchor", "mutual_following",
                "is_moderator", "is_subscriber", "is_gift_giver"
            ],
            "stable_user_identity": "Use user.user_id first, then unique_id/display_id only as fallback. Never use nickname or nickname+level as an analytical identity key.",
            "comment_dimensions": [
                "event_subtype", "message", "original_message", "language", "emotes",
                "content_kind", "unrecognized_emote"
            ],
            "emote_dimensions": ["emote_id", "name", "image_url", "image_urls"],
            "gift_dimensions": [
                "gift_id", "name", "name_en", "name_ja", "catalog_name", "display_name",
                "localization_key", "name_source", "name_ja_event_path", "name_ja_event_text",
                "type", "quantity", "diamond_count", "icon_url", "image_url", "image_urls",
                "catalog_path"
            ],
            "like_dimensions": ["count", "total"],
            "envelope_dimensions": [
                "envelope_id", "business_type", "business_kind", "lifecycle", "lifecycle_source",
                "envelope_idc", "diamond_count", "people_count", "total_spend_coins",
                "treasure_pool_coins", "promotion_coins", "recipient_count", "unpack_at", "create_at",
                "sender_user_id", "sender_name", "room_id", "skin_id", "follow_show_status",
                "display", "event_class", "common_method", "result_message",
                "correlation_method", "result_payload_fingerprint",
                "envelope_info_raw", "display_raw", "protocol_methods", "protocol_hints",
                "wire_fallback", "wire_payload_sha256", "wire_payload_size_bytes",
                "wire_common_msg_id", "wire_outer_msg_id", "wire_common_create_time",
                "delivery_state", "complete", "source_gap", "incomplete_reason", "amount_observed", "amount_source", "amount_evidence_msg_id", "amount_evidence_payload_sha256", "payload_amount_present", "field_presence",
                "recovery_method", "recovery_source_method", "recovery_source_msg_id", "recovery_payload_sha256"
            ],
            "envelope_identity": "Lifecycle joins use room_id + envelope_id. Lifecycle is allowed to cross Collector sessions.",
            "portal_result_dimensions": [
                "method", "msg_id", "message", "texts", "ascii_id_candidates", "payload_size_bytes",
                "payload_fingerprint", "correlation_method", "matched_envelope_id", "matched_collector_session_id"
            ],
            "status_dimensions": [
                "phase", "reason", "attempt", "delay_seconds", "downtime_seconds", "disconnect_count"
            ],
            "tiktok_system_dimensions": [
                "event_subtype", "message", "system.decoded", "system.message_candidate",
                "system.event_class", "system.common_method", "system.texts",
                "system.protocol_methods", "system.protocol_hints"
            ],
            "clean_policy": {
                "decoded_only": True,
                "note": "Undecoded TikTok system/banner events are retained in RAW/protocol_watch and counted as tt_system_raw_only, not emitted as analytical CLEAN rows. Portal results promoted from UnknownEvent are emitted as envelope lifecycle=result."
            },
            "raw_policy": {
                "file": self.raw_jsonl.name,
                "mode": RAW_MODE,
                "compressed_cap_bytes": RAW_DIAGNOSTIC_MAX_BYTES,
                "note": "RAW is protocol diagnostics, not the analytical source of truth. Unknown, envelope, TikTok-system and Portal-result traffic is retained according to the diagnostic policy; known high-frequency events are sampled.",
                "protocol_watch_file": self.protocol_watch_file.name,
                "protocol_watch_note": "Compact diagnostics for envelope, TikTok-system, Portal-result and unknown protocol events.",
                "treasure_wire_watch_file": self.treasure_wire_watch_file.name,
                "treasure_wire_watch_note": "v3.17.1 adds explicit 1000+ mapped-amount markers plus diagnostic-only exact-1000 scans around treasure lifecycle events; generic numeric values are never promoted without mapped protocol evidence.",
                "treasure_wire_watch_cap_bytes": TREASURE_WIRE_WATCH_MAX_BYTES,
                "wire_messages_file": self.wire_messages_file.name,
                "wire_messages_note": "Every unique ProtoMessageFetchResult inner method payload is captured verbatim while LIVE is active. v3.17.1 discards this generic full-wire archive after session finalization by default; set TLC_KEEP_FULL_RAW=1 only for an explicit permanent forensic run.",
                "wire_messages_cap_bytes": WIRE_MESSAGE_CAPTURE_MAX_BYTES,
                "websocket_messages_preparse_file": self.websocket_messages_file.name,
                "websocket_messages_preparse_note": "Vendored TikTokLive transport captures each complete WebSocket payload while LIVE is active. v3.17.1 removes this full preparse stream on finalized sessions by default, retaining targeted treasure evidence and analytical outputs.",
                "websocket_messages_preparse_cap_bytes": WEBSOCKET_MESSAGE_CAPTURE_MAX_BYTES
            },
            "human_files": {
                "events": "csv/events.csv",
                "users": "csv/users.csv",
                "gifts": "csv/gifts.csv",
                "summary": "csv/summary.csv",
                "excel": "session.xlsx",
                "note": "events.csv and Excel share the same detail columns so RoomID/UserID/emotes/envelope/status semantics are not silently lost in human exports."
            }
        }
        (self.session_dir / "schema.json").write_text(
            json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _gift_ja_coverage(self):
        observed = {}
        sources = Counter()
        for rec in self.structured:
            st = rec.get("structured") or {}
            g = st.get("gift") if isinstance(st.get("gift"), dict) else None
            if not g:
                continue
            key = str(g.get("gift_id") or g.get("name_en") or g.get("name") or "")
            if not key:
                continue
            observed[key] = bool(g.get("name_ja"))
            if g.get("name_ja"):
                sources[str(g.get("name_source") or "unknown")] += 1
        return {
            "observed_unique_gifts": len(observed),
            "observed_unique_gifts_with_ja_name": sum(1 for v in observed.values() if v),
            "observed_unique_gifts_without_ja_name": sum(1 for v in observed.values() if not v),
            "observed_ja_name_source_event_counts": dict(sources),
        }

    def _update_gift_catalog_summary_coverage(self):
        try:
            payload = {}
            if self.gift_catalog_summary_file.exists():
                payload = json.loads(self.gift_catalog_summary_file.read_text(encoding="utf-8"))
            payload.update(self._gift_ja_coverage())
            payload["collector_version"] = VERSION
            payload["schema_version"] = SCHEMA_VERSION
            payload["collector_session_id"] = self.collector_session_id
            self.gift_catalog_summary_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            self.storage_errors["gift_catalog_summary_coverage_failed"] += 1
            self.write_log(f"GIFT CATALOG COVERAGE ERROR: {e!r}")

    def _treasure_health_summary(self):
        """Operator/AI-facing treasure status without interpreting missing bytes as zero."""
        groups = {}
        for rec in self.structured:
            st = rec.get("structured") if isinstance(rec.get("structured"), dict) else {}
            typ = st.get("type") or rec.get("kind")
            if typ not in {"treasure_box", "envelope"}:
                continue
            env = st.get("envelope") if isinstance(st.get("envelope"), dict) else (st.get("treasure_box") if isinstance(st.get("treasure_box"), dict) else {})
            eid = str(env.get("envelope_id") or "").strip()
            key = eid or f"msg:{rec.get('msg_id') or rec.get('captured_at') or len(groups)}"
            g = groups.setdefault(key, {"envelope_id": eid or None, "lifecycles": set(), "amounts": set(), "source_gap": False, "correlated": False})
            life = str(env.get("lifecycle") or st.get("event_subtype") or "").strip()
            if life:
                g["lifecycles"].add(life)
            for field in ("diamond_count", "treasure_pool_coins", "total_spend_coins"):
                try:
                    n = int(env.get(field))
                except Exception:
                    n = 0
                if n > 0:
                    g["amounts"].add(n)
                    break
            g["source_gap"] = bool(g["source_gap"] or env.get("source_gap"))
            g["correlated"] = bool(g["correlated"] or str(env.get("amount_source") or "") == "correlated_prior_envelope")
        known = sum(1 for g in groups.values() if len(g["amounts"]) == 1)
        conflict = sum(1 for g in groups.values() if len(g["amounts"]) > 1)
        cleanup_unknown = sum(1 for g in groups.values() if not g["amounts"] and "cleanup" in g["lifecycles"])
        wire_seen = int(self.counts_raw.get("treasure_wire_envelope_seen", 0) or 0)
        positive_wire = sum(1 for x in self._envelope_amount_state.values() if int(x.get("amount") or 0) > 0)
        verdict = "no_envelope_observed"
        if conflict:
            verdict = "amount_conflict"
        elif known or positive_wire:
            verdict = "positive_amount_observed"
        elif cleanup_unknown or int(self.counts_raw.get("portal_upstream_gap", 0) or 0):
            verdict = "cleanup_only_upstream_gap"
        elif wire_seen:
            verdict = "envelope_observed_amount_unknown"
        return {
            "verdict": verdict,
            "entities_seen": len(groups),
            "entities_amount_known": known,
            "entities_amount_conflict": conflict,
            "cleanup_without_amount": cleanup_unknown,
            "wire_envelope_messages": wire_seen,
            "wire_positive_amount_entities": positive_wire,
            "correlated_cleanup_entities": sum(1 for g in groups.values() if g["correlated"]),
            "portal_upstream_gaps": int(self.counts_raw.get("portal_upstream_gap", 0) or 0),
            "gift_panel_updates_excluded": int(self.counts_raw.get("gift_panel_update_excluded_from_treasure", 0) or 0),
            "wire_decode_failures": int(self.counts_raw.get("treasure_wire_envelope_decode_failed", 0) or 0),
            "named_unknown_candidates": int(self.counts_raw.get("treasure_wire_named_candidate", 0) or 0),
            "method_counts": dict(self._wire_method_counts.most_common()),
            "policy": "Only mapped positive amount fields or exact-ID prior lifecycle evidence establish amount; unknown never becomes zero.",
        }

    def export_ai_json(self):
        user_ids = set()
        gift_ids = set()
        for rec in self.structured:
            st = rec.get("structured") or {}
            u = st.get("user") or {}
            if isinstance(u, dict):
                key = u.get("user_id") or u.get("unique_id") or u.get("display_id") or u.get("nickname")
                if key:
                    user_ids.add(str(key))
            g = st.get("gift") or {}
            if isinstance(g, dict):
                key = g.get("gift_id") or g.get("name_en") or g.get("name")
                if key:
                    gift_ids.add(str(key))
        self._write_machine_schema()
        self._update_gift_catalog_summary_coverage()
        room_model = self.room_model_snapshot()
        out = {
            "schema_version": SCHEMA_VERSION,
            "collector": {"name": "TikTok LIVE Collector", "version": VERSION},
            "session": {
                "collector_session_id": self.collector_session_id,
                "target": self.target,
                **room_model,
                "data_root": str(DATA),
                "started_at": self.started.isoformat(),
                "ended_at": now_iso(),
                "all_event_counts": dict(self.counts_all),
                "raw_diagnostic_counts": dict(self.counts_raw),
                "clean_counts": dict(self.counts_clean),
                "unknown_method_counts": dict(self.unknown_method_counts),
                "storage_counts": dict(self.storage_errors),
                "parser_error_counts": dict(PARSER_EVENT_COUNTS),
                "raw_mode": RAW_MODE,
                "raw_cap_bytes": RAW_DIAGNOSTIC_MAX_BYTES,
                "unique_users_seen": len(user_ids),
                "unique_gifts_seen": len(gift_ids),
                "gift_ja_coverage": self._gift_ja_coverage(),
                "end_reason": self.end_reason,
                "connection_continuity": self.connection_snapshot(),
                "treasure_health": self._treasure_health_summary(),
            },
            "files": {
                "events": "events_clean.jsonl.gz",
                "schema": "schema.json",
                "raw_diagnostics": self.raw_jsonl.name,
                "protocol_watch": self.protocol_watch_file.name,
                "treasure_wire_watch": self.treasure_wire_watch_file.name,
                "wire_messages": self.wire_messages_file.name,
                "websocket_messages_preparse": self.websocket_messages_file.name,
                "human_csv_directory": "csv",
                "excel": "session.xlsx",
            },
            "data_contract": {
                "events_self_contained": True,
                "external_join_required": False,
                "analytical_dimensions_preserved": True,
                "protocol_raw_is_diagnostic": True,
                "collector_session_room_separated": True,
                "human_exports_preserve_stable_ids": True,
            },
            "note": "Schema 4.0 / Collector 3.11: source provenance is explicit; treasure amount is accepted only from mapped positive protocol evidence or exact-ID prior lifecycle correlation. GiftPanel updates are explicitly excluded from treasure. No numeric guessing.",
        }
        (self.session_dir / "session_ai.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.event_counts_file.write_text(
            json.dumps({
                "all": dict(self.counts_all), "raw": dict(self.counts_raw),
                "clean": dict(self.counts_clean), "unknown_methods": dict(self.unknown_method_counts),
                "room_model": room_model,
                "treasure_health": self._treasure_health_summary(),
            }, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @staticmethod
    def _csv_scalar(value):
        if value is None:
            return ""
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return str(value)

    @staticmethod
    def _user_key_for_export(user):
        if not isinstance(user, dict):
            return ""
        return str(user.get("user_id") or user.get("unique_id") or user.get("display_id") or user.get("nickname") or "")

    @staticmethod
    def _detail_headers():
        return [
            "CapturedAt","CreateTime","CollectorSessionID","RoomID","MsgID","Kind","Type","EventSubtype","RawEventClass",
            "Nickname","UniqueID","DisplayID","UserID","SecUID","UserLevel","FanClub","FanClubLevel",
            "Content","Message","OriginalMessage","Language","ContentKind","UnrecognizedEmote","EmoteNames","EmoteIDs","EmoteImageURLs",
            "Gift","GiftEN","GiftJA","GiftCatalogName","GiftDisplayName","GiftI18NKey","GiftNameSource","GiftID","Qty","UnitDiamonds","TotalDiamonds","GiftIconURL","GiftImageURL",
            "EnvelopeID","EnvelopeBusinessType","EnvelopeBusinessKind","EnvelopeLifecycle","EnvelopeLifecycleSource","EnvelopeDiamonds","EnvelopePeople","EnvelopeTotalSpendCoins","EnvelopeTreasurePoolCoins","EnvelopePromotionCoins","EnvelopeRecipientCount","EnvelopeUnpackAt","EnvelopeCreateAt","EnvelopeSenderUserID","EnvelopeSenderName","EnvelopeRoomID","EnvelopeDisplay","EnvelopeCorrelationMethod",
            "PortalResultMessage","PortalResultMethod","PortalResultPayloadFingerprint","PortalMatchedCollectorSessionID",
            "StatusPhase","StatusReason","StatusAttempt","StatusDelaySeconds","StatusDowntimeSeconds","StatusDisconnectCount",
            "SystemDecoded","SystemEventClass","SystemCommonMethod","SystemMessageCandidate",
            "LikeCount","LikeTotal"
        ]

    def _detail_row(self, rec):
        st = rec.get("structured") if isinstance(rec.get("structured"), dict) else {}
        u = st.get("user") if isinstance(st.get("user"), dict) else {}
        g = st.get("gift") if isinstance(st.get("gift"), dict) else {}
        env = st.get("envelope") if isinstance(st.get("envelope"), dict) else st.get("treasure_box") if isinstance(st.get("treasure_box"), dict) else {}
        pr = st.get("portal_result") if isinstance(st.get("portal_result"), dict) else {}
        sysinfo = st.get("system") if isinstance(st.get("system"), dict) else {}
        emotes = [e for e in (st.get("emotes") or []) if isinstance(e, dict)]
        try:
            qty = int(g.get("quantity") or 1) if g else 0
        except Exception:
            qty = 1 if g else 0
        try:
            unit = int(g.get("diamond_count") or 0) if g else 0
        except Exception:
            unit = 0
        emote_names = " | ".join(str(e.get("name") or "") for e in emotes if e.get("name"))
        emote_ids = " | ".join(str(e.get("emote_id") or "") for e in emotes if e.get("emote_id"))
        emote_urls = " | ".join(str(e.get("image_url") or "") for e in emotes if e.get("image_url"))
        raw_message = str(st.get("message") or "")
        marker_only = bool(raw_message) and all(ch in {"\ufffc", "\ufffd", " ", "\t", "\r", "\n"} for ch in raw_message)
        if emote_ids and (not raw_message.strip() or marker_only):
            content = "[EMOTE: " + emote_ids + "]"
        elif raw_message:
            content = raw_message
        elif st.get("type") == "status":
            content = " / ".join(str(x) for x in (st.get("phase"), st.get("reason")) if x not in (None, ""))
        elif st.get("type") in {"connect", "disconnect"}:
            content = str(st.get("type"))
        else:
            content = ""
        return [
            rec.get("captured_at"), rec.get("create_time"), rec.get("collector_session_id") or self.collector_session_id,
            rec.get("room_id"), rec.get("msg_id"), rec.get("kind"), st.get("type") or rec.get("kind"), st.get("event_subtype"), rec.get("raw_event_class"),
            u.get("nickname"),u.get("unique_id"),u.get("display_id"),u.get("user_id"),u.get("sec_uid"),u.get("user_level"),u.get("fan_club_name"),u.get("fan_club_level"),
            content,raw_message,st.get("original_message"),st.get("language"),st.get("content_kind"),st.get("unrecognized_emote"),emote_names,emote_ids,emote_urls,
            g.get("name") or g.get("name_en"),g.get("name_en"),g.get("name_ja"),g.get("catalog_name"),g.get("display_name"),g.get("localization_key"),g.get("name_source"),g.get("gift_id"),qty if g else "",unit if g else "",qty*unit if g else "",g.get("icon_url"),g.get("image_url"),
            env.get("envelope_id"),env.get("business_type"),env.get("business_kind"),env.get("lifecycle") or (envelope_lifecycle(env) if env else ""),env.get("lifecycle_source"),env.get("diamond_count"),env.get("people_count"),env.get("total_spend_coins"),env.get("treasure_pool_coins"),env.get("promotion_coins"),env.get("recipient_count"),env.get("unpack_at"),env.get("create_at"),env.get("sender_user_id"),env.get("sender_name"),env.get("room_id"),env.get("display"),env.get("correlation_method"),
            pr.get("message") or env.get("result_message"),pr.get("method"),pr.get("payload_fingerprint") or env.get("result_payload_fingerprint"),pr.get("matched_collector_session_id"),
            st.get("phase"),st.get("reason"),st.get("attempt"),st.get("delay_seconds"),st.get("downtime_seconds"),st.get("disconnect_count"),
            sysinfo.get("decoded"),sysinfo.get("event_class"),sysinfo.get("common_method"),sysinfo.get("message_candidate"),
            st.get("count"),st.get("total"),
        ]

    def export_csv(self):
        """Human-readable UTF-8 exports that preserve stable analytical dimensions."""
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        headers = self._detail_headers()
        user_stats = {}
        gift_stats = {}

        with (self.csv_dir / "events.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f); w.writerow(headers)
            for rec in self.structured:
                w.writerow([self._csv_scalar(v) for v in self._detail_row(rec)])
                st = rec.get("structured") or {}
                u = st.get("user") if isinstance(st.get("user"), dict) else {}
                typ = st.get("type") or rec.get("kind")
                uk = self._user_key_for_export(u)
                if uk:
                    cur = user_stats.setdefault(uk, {
                        "profile": {}, "first": rec.get("captured_at"), "last": rec.get("captured_at"),
                        "comments": 0, "gifts": 0, "gift_items": 0, "gift_value": 0,
                        "likes": 0, "joins": 0, "shares": 0, "follows": 0,
                        "envelope_events": 0, "portal_events": 0,
                    })
                    for k, v in u.items():
                        if v not in (None, "", [], {}): cur["profile"][k] = v
                    cur["last"] = rec.get("captured_at")
                    if typ == "comment": cur["comments"] += 1
                    elif typ == "gift":
                        gg = st.get("gift") or {}
                        try: q = int(gg.get("quantity") or 1)
                        except Exception: q = 1
                        try: unitv = int(gg.get("diamond_count") or 0)
                        except Exception: unitv = 0
                        cur["gifts"] += 1; cur["gift_items"] += q; cur["gift_value"] += q * unitv
                    elif typ == "like": cur["likes"] += int(st.get("count") or 0)
                    elif typ == "join": cur["joins"] += 1
                    elif typ == "share": cur["shares"] += 1
                    elif typ == "follow": cur["follows"] += 1
                    elif typ == "envelope":
                        cur["envelope_events"] += 1
                        env = st.get("envelope") or {}
                        if env.get("business_kind") == "portal": cur["portal_events"] += 1
                if typ == "gift":
                    gg = st.get("gift") or {}
                    gk = str(gg.get("gift_id") or gg.get("name_en") or gg.get("name") or "")
                    if gk:
                        cur = gift_stats.setdefault(gk, {"profile":{},"quantity":0,"value":0,"events":0,"senders":set(),"first":rec.get("captured_at"),"last":rec.get("captured_at")})
                        for k,v in gg.items():
                            if v not in (None,"",[],{}): cur["profile"][k]=v
                        try: q=int(gg.get("quantity") or 1)
                        except Exception: q=1
                        try: unitv=int(gg.get("diamond_count") or 0)
                        except Exception: unitv=0
                        cur["quantity"]+=q; cur["value"]+=q*unitv; cur["events"]+=1; cur["last"]=rec.get("captured_at")
                        if uk: cur["senders"].add(uk)

        user_headers = [
            "Nickname","UniqueID","DisplayID","UserID","SecUID","Verified","UserLevel","FanClub","FanClubLevel",
            "FollowingCount","FollowerCount","CommentCount","GiftEvents","GiftItems","GiftValueDiamonds",
            "EnvelopeEvents","PortalEvents","LikeCount","JoinCount","ShareCount","FollowCount","FirstSeen","LastSeen"
        ]
        with (self.csv_dir / "users.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w=csv.writer(f); w.writerow(user_headers); rows=[]
            for key,v in user_stats.items():
                u=v["profile"]
                rows.append([u.get("nickname"),u.get("unique_id"),u.get("display_id"),u.get("user_id") or key,u.get("sec_uid"),u.get("verified"),u.get("user_level"),u.get("fan_club_name"),u.get("fan_club_level"),u.get("following_count"),u.get("follower_count"),v["comments"],v["gifts"],v["gift_items"],v["gift_value"],v["envelope_events"],v["portal_events"],v["likes"],v["joins"],v["shares"],v["follows"],v["first"],v["last"]])
            rows.sort(key=lambda r:(-(int(r[14] or 0)),-(int(r[11] or 0)),str(r[0] or "")))
            for row in rows: w.writerow([self._csv_scalar(x) for x in row])

        gift_headers=["GiftID","Gift","GiftEN","GiftJA","GiftType","UnitDiamonds","GiftDisplayName","GiftI18NKey","GiftNameSource","IconURL","ImageURL","Events","Quantity","TotalDiamonds","UniqueSenders","FirstSeen","LastSeen"]
        with (self.csv_dir / "gifts.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w=csv.writer(f); w.writerow(gift_headers); rows=[]
            for key,v in gift_stats.items():
                g=v["profile"]
                rows.append([g.get("gift_id") or key,g.get("name"),g.get("name_en"),g.get("name_ja"),g.get("type"),g.get("diamond_count"),g.get("display_name"),g.get("localization_key"),g.get("name_source"),g.get("icon_url"),g.get("image_url"),v["events"],v["quantity"],v["value"],len(v["senders"]),v["first"],v["last"]])
            rows.sort(key=lambda r:(-(int(r[13] or 0)),str(r[1] or "")))
            for row in rows: w.writerow([self._csv_scalar(x) for x in row])

        room_model=self.room_model_snapshot()
        with (self.csv_dir / "summary.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w=csv.writer(f); w.writerow(["Item","Value"])
            summary={"CollectorVersion":VERSION,"SchemaVersion":SCHEMA_VERSION,"CollectorSessionID":self.collector_session_id,"Target":self.target,"RoomID":room_model.get("room_id") or "","PrimaryRoomID":room_model.get("primary_room_id") or "","RoomIDs":" | ".join(room_model.get("room_ids") or []),"StartedAt":self.started.isoformat(),"EndedAt":now_iso(),"UniqueUsers":len(user_stats),"UniqueGifts":len(gift_stats)}
            for k,v in sorted(self.counts_clean.items()): summary[f"CLEAN {k}"]=v
            for k,v in sorted(self.unknown_method_counts.items()): summary[f"UNKNOWN_METHOD {k}"]=v
            for k,v in summary.items(): w.writerow([k,self._csv_scalar(v)])

    def export_excel(self):
        if Workbook is None:
            return
        wb=Workbook(); wb.remove(wb.active)
        headers=self._detail_headers()
        sheet_defs=[
            ("全部", lambda r: True),
            ("评论", lambda r: (r.get("structured") or {}).get("type")=="comment"),
            ("礼物", lambda r: (r.get("structured") or {}).get("type")=="gift"),
            ("Envelope", lambda r: (r.get("structured") or {}).get("type")=="envelope"),
            ("入场", lambda r: (r.get("structured") or {}).get("type")=="join"),
            ("点赞", lambda r: (r.get("structured") or {}).get("type")=="like"),
            ("分享", lambda r: (r.get("structured") or {}).get("type")=="share"),
            ("关注", lambda r: (r.get("structured") or {}).get("type")=="follow"),
            ("系统状态", lambda r: (r.get("structured") or {}).get("type") in {"status","connect","disconnect","tt_system"}),
        ]
        for title,pred in sheet_defs:
            ws=wb.create_sheet(title); ws.append(headers)
            for cell in ws[1]: cell.font=Font(bold=True)
            for rec in self.structured:
                if pred(rec): ws.append(self._detail_row(rec))
            ws.freeze_panes="A2"; ws.auto_filter.ref=ws.dimensions
            for i,h in enumerate(headers,1):
                width=18
                if h in {"CapturedAt","CreateTime"}: width=24
                elif h in {"Content","Message","OriginalMessage","PortalResultMessage","SystemMessageCandidate"}: width=50
                elif h.endswith("URL") or h.endswith("URLs"): width=45
                elif h in {"UserID","SecUID","MsgID","RoomID","CollectorSessionID","EnvelopeID"}: width=26
                ws.column_dimensions[get_column_letter(i)].width=width
        ws=wb.create_sheet("统计"); ws.append(["项目","数量"])
        for c in ws[1]: c.font=Font(bold=True)
        room_model=self.room_model_snapshot()
        ws.append(["CollectorSessionID",self.collector_session_id]); ws.append(["RoomIDs"," | ".join(room_model.get("room_ids") or [])])
        for k,v in sorted(self.counts_all.items()): ws.append([f"ALL {k}",v])
        for k,v in sorted(self.counts_raw.items()): ws.append([f"RAW {k}",v])
        for k,v in sorted(self.counts_clean.items()): ws.append([f"CLEAN {k}",v])
        for k,v in sorted(self.unknown_method_counts.items()): ws.append([f"UNKNOWN_METHOD {k}",v])
        for k,v in sorted(self.storage_errors.items()): ws.append([f"STORAGE {k}",v])
        ws.column_dimensions["A"].width=46; ws.column_dimensions["B"].width=30
        wb.save(self.session_dir / "session.xlsx")

    async def run(self):
        self.write_log(f"START {self.target}")

        # v2.19.0: retry forever for abnormal connection loss. The delay rises
        # to 120 s and then stays there. Manual stop is the only path that can
        # interrupt a reconnect wait immediately. A subsequent UserOfflineError
        # after a previously successful connection is treated as LIVE ended.
        self.transport = ConnectionTransport(self.write_log)
        retry_delay = 3
        self._stop_event = asyncio.Event()
        ever_connected = False
        offline_confirmations = 0

        try:
            while not self.stop_requested:
                if ever_connected:
                    self.connection_state = "reconnecting"
                elif self.reconnect_attempt == 0:
                    self.connection_state = "starting"

                try:
                    self.build_client()
                    if self.reconnect_attempt > 0:
                        self.write_log(
                            f"RECONNECT attempt={self.reconnect_attempt} target={self.target}"
                        )

                    await self.transport.run(self._stop_event)
                    ever_connected = ever_connected or self.counts_clean.get("connect", 0) > 0
                    offline_confirmations = 0

                    if self.stop_requested:
                        self.end_reason = "manual_stop"
                        break

                    # TikTokLive may return from connect() after a socket close
                    # without raising. Treat that as abnormal first, reconnect,
                    # and let the next connection attempt decide whether the LIVE
                    # actually ended (UserOfflineError).
                    retry_delay = self.transport.policy.failure(None)
                    if self.reconnect_started_at is None:
                        self._begin_reconnect("connect_returned")
                    else:
                        self.connection_state = "reconnecting"
                        self.last_disconnect_reason = "connect_returned"
                    self._status_event(
                        "reconnecting",
                        reason="connect_returned",
                        disconnect_count=self.disconnect_count,
                    )

                except Exception as e:
                    if self.stop_requested:
                        self.end_reason = "manual_stop"
                        break

                    retry_delay = self.transport.failed(e)
                    text = repr(e)
                    cls = e.__class__.__name__
                    is_offline = "UserOfflineError" in cls or "is offline" in text.lower()
                    ever_connected = ever_connected or self.counts_clean.get("connect", 0) > 0

                    if is_offline:
                        if ever_connected:
                            offline_confirmations += 1
                            if offline_confirmations >= 2:
                                self.end_reason = "live_ended"
                                self.connection_state = "stopped"
                                self.last_disconnect_reason = "live_ended"
                                self._status_event(
                                    "live_ended",
                                    reason=explain_connection_error(e),
                                    disconnect_count=self.disconnect_count,
                                )
                                self.write_log("LIVE ENDED: remote reports offline twice after prior connection")
                                break
                            # One offline response can be a transient edge/API race.
                            # Confirm it once more before ending the whole session.
                            if self.reconnect_started_at is None:
                                self._begin_reconnect("offline_confirmation")
                            else:
                                self.connection_state = "reconnecting"
                                self.last_disconnect_reason = "offline_confirmation"
                            self.write_log("OFFLINE CONFIRMATION 1/2: retry once before ending LIVE")
                        else:
                            # Starting an already-offline account is still a user-facing
                            # connection error rather than an endless background loop.
                            self.end_reason = "offline_before_connect"
                            raise
                    else:
                        offline_confirmations = 0

                    if self.reconnect_started_at is None:
                        self._begin_reconnect(explain_connection_error(e))
                    else:
                        self.connection_state = "reconnecting"
                        self.last_disconnect_reason = explain_connection_error(e)
                        self.last_disconnect_at = now_dt()

                    self.write_log(
                        f"RECONNECTABLE ERROR class={cls} reason={self.last_disconnect_reason} "
                        f"error_class={type(e).__name__}"
                    )

                finally:
                    await self.transport.dispose()

                if self.stop_requested:
                    self.end_reason = "manual_stop"
                    break

                self.reconnect_attempt += 1
                delay = retry_delay
                self.connection_state = "reconnecting"
                self._status_event(
                    "reconnecting",
                    reason=self.last_disconnect_reason or "unexpected_disconnect",
                    attempt=self.reconnect_attempt,
                    delay_seconds=delay,
                    disconnect_count=self.disconnect_count,
                )
                self.write_log(
                    f"RECONNECT WAIT attempt={self.reconnect_attempt} delay={delay}s "
                    f"reason={self.last_disconnect_reason}"
                )
                if not shadow_quiet_mode():
                    try:
                        print(
                            f"[CONNECT] 异常断线，{delay} 秒后自动重连 "
                            f"(第 {self.reconnect_attempt} 次；不会新建 session)…",
                            flush=True,
                        )
                    except (UnicodeEncodeError, OSError):
                        pass
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                if self._stop_event.is_set() or self.stop_requested:
                    self.end_reason = "manual_stop"
                    break

            if self.end_reason is None:
                self.end_reason = "manual_stop" if self.stop_requested else "completed"
            if self.connection_state not in {"stopped", "error"}:
                self.connection_state = "stopped"

        finally:
            if self.reconnect_started_at is not None:
                try:
                    self.total_downtime_seconds += max(0.0, (now_dt() - self.reconnect_started_at).total_seconds())
                except Exception:
                    pass
                self.reconnect_started_at = None
            # A raw-envelope rescue intentionally waits briefly so the normal parser can win.
            # Before sealing/exporting the session, give any just-arrived treasure fallback
            # task a final chance to commit; otherwise a box arriving at LIVE end could be lost.
            pending_treasure = [t for t in self._treasure_fallback_tasks if not t.done()]
            if pending_treasure:
                try:
                    done, pending = await asyncio.wait(pending_treasure, timeout=1.25)
                    if pending:
                        self.write_log(f"TREASURE WIRE FINALIZE pending={len(pending)} after timeout")
                except Exception as e:
                    self.write_log(f"TREASURE WIRE FINALIZE ERROR: {e!r}")
            pending_portal = [t for t in self._portal_probe_tasks if not t.done()]
            if pending_portal:
                try:
                    done, pending = await asyncio.wait(pending_portal, timeout=4.5)
                    if pending:
                        self.write_log(f"PORTAL RECOVERY FINALIZE pending={len(pending)} after timeout")
                except Exception as e:
                    self.write_log(f"PORTAL RECOVERY FINALIZE ERROR: {e!r}")
            # Seal the final TikTok-room connection segment before session metadata is exported.
            self._close_room_connection(self.end_reason or self.last_disconnect_reason or "session_end")
            # Human/derived exports must never prevent the primary CLEAN stream from being
            # finalized.  Each export fails independently; compression is always attempted last.
            for _name, _fn in (("AI JSON", self.export_ai_json), ("CSV", self.export_csv), ("Excel", self.export_excel)):
                try:
                    _fn()
                except Exception as e:
                    self.storage_errors[f"{_name.lower().replace(' ', '_')}_export_failed"] += 1
                    self.write_log(f"EXPORT ERROR {_name}: {e!r}")
                    traceback.print_exc()
            try:
                self.finalize_storage()
            except Exception as e:
                self.storage_errors["events_clean_finalize_failed"] += 1
                self.write_log(f"FINALIZE ERROR: {e!r}")
                traceback.print_exc()

            self.write_log(
                f"END reason={self.end_reason} reconnects={self.disconnect_count} "
                f"downtime={self.total_downtime_seconds:.3f}s "
                f"all={dict(self.counts_all)} raw={dict(self.counts_raw)} "
                f"clean={dict(self.counts_clean)} storage={dict(self.storage_errors)}"
            )


def explain_connection_error(exc):
    text = repr(exc)
    cls = exc.__class__.__name__

    if "UserOfflineError" in cls or "is offline" in text:
        return tr("reason_offline")
    code = status_code(exc)
    if code is not None:
        if code == 400:
            return tr("reason_http400")
        return f"连接服务返回 HTTP {code}（{cls}）"
    if "Timeout" in cls or "timed out" in text.lower():
        return tr("reason_timeout")
    if (
        "ConnectionError" in cls
        or "getaddrinfo" in text
        or "Network" in cls
        or "WinError" in text
    ):
        return tr("reason_network")

    return f"{tr('reason_unknown')} ({cls})"

def log_connection_exception(target, exc):
    try:
        with CONNECTION_ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write("=" * 80 + "\n")
            f.write(f"[{now_iso()}] target={target}\n")
            f.write(json.dumps(safe_error(exc), ensure_ascii=False))
            f.write("\n")
    except Exception:
        pass

def print_start_banner():
    print("=" * 68)
    print(f"TikTok LIVE Collector v{VERSION}")
    print(tr("subtitle"))
    print("=" * 68)

def prompt_target():
    while True:
        print_start_banner()
        target = input(tr("target_prompt")).strip()
        if target.lower() == "l":
            choose_language()
            try:
                os.system("cls")
            except Exception:
                pass
            continue
        if not target:
            print(tr("no_target"))
            print()
            continue
        return target

async def run_one_session(target):
    collector = Collector(target)
    stop_requested = asyncio.Event()

    def request_stop(*_):
        if not stop_requested.is_set():
            print("\n" + tr("stopping"), flush=True)
            stop_requested.set()

    try:
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)
    except Exception:
        pass

    task = asyncio.create_task(collector.run(), name="collector-main")
    waiter = asyncio.create_task(stop_requested.wait(), name="collector-stop-wait")
    keyboard = asyncio.create_task(keyboard_watcher(collector, stop_requested), name="collector-keyboard")

    try:
        done, pending = await asyncio.wait(
            {task, waiter},
            return_when=asyncio.FIRST_COMPLETED,
        )

        if waiter.done() and not task.done():
            try:
                collector.request_stop()
                if collector.client is not None:
                    await collector.client.disconnect()
            except Exception as e:
                collector.write_log(f"DISCONNECT ERROR: {e}")
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            except asyncio.TimeoutError:
                collector.write_log("COLLECTOR STOP TIMEOUT: cancelling main task")
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        exc = None
        if task.done() and not task.cancelled():
            try:
                exc = task.exception()
            except Exception as e:
                exc = e
        return collector, exc

    finally:
        # Every helper task created here is always cancelled AND awaited.
        # This specifically prevents 'Task was destroyed but it is pending!'.
        for helper in (waiter, keyboard):
            if helper is not None and not helper.done():
                helper.cancel()
            if helper is not None:
                try:
                    await helper
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    try:
                        collector.write_log(f"HELPER TASK STOP ERROR: {e}")
                    except Exception:
                        pass

async def keyboard_watcher(collector, stop_requested):
    """
    Windows console controls.

    0..6
        switch display mode

    Paging in modes 1..6:
        A / J / Left / PgUp    older page
        D / L / Right / PgDn   newer page
        G / Home               oldest page
        E / End                newest page and resume follow-newest

    H / ?
        menu/help

    Ctrl+C
        stop
    """
    while not stop_requested.is_set():
        try:
            if not msvcrt.kbhit():
                await asyncio.sleep(0.03)
                continue

            ch = msvcrt.getwch()

            # Mode switches
            if ch in "0123456":
                collector.set_display_mode(int(ch))
                continue

            # Help
            if ch in ("h", "H", "?"):
                collector.print_menu()
                continue

            # Guaranteed ASCII paging keys.
            if ch in ("a", "A", "j", "J"):
                collector.page_older()
                continue

            if ch in ("d", "D", "l", "L"):
                collector.page_newer()
                continue

            if ch in ("g", "G"):
                collector.page_oldest()
                continue

            if ch in ("e", "E"):
                collector.page_latest()
                continue

            # Windows extended keys.
            if ch in ("\x00", "\xe0"):
                # Wait briefly for scan-code byte.
                ext = None
                for _ in range(40):
                    if msvcrt.kbhit():
                        ext = msvcrt.getwch()
                        break
                    await asyncio.sleep(0.0025)

                if ext is None:
                    continue

                if ext in ("K", "I"):          # Left / PageUp
                    collector.page_older()
                elif ext in ("M", "Q"):        # Right / PageDown
                    collector.page_newer()
                elif ext == "G":               # Home
                    collector.page_oldest()
                elif ext == "O":               # End
                    collector.page_latest()

        except Exception as e:
            try:
                collector.write_log(f"KEYBOARD WATCHER ERROR: {e}")
            except Exception:
                pass

        await asyncio.sleep(0.01)



async def amain():
    target = None

    while True:
        if target is None:
            try:
                os.system("cls")
            except Exception:
                pass
            target = prompt_target()

            cfg = {
                "last_target": normalize_target(target),
                "updated_at": now_iso(),
                "base": str(BASE),
            }
            (CONFIG / "last.json").write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        collector, exc = await run_one_session(target)

        if exc is None:
            print(f"\n{tr('data_saved')}：{collector.session_dir}")
            print("  events_clean.jsonl.gz   (AI/API：完整结构化业务事件，自包含)")
            print("  events_raw.jsonl.gz     (选择性协议诊断 RAW)")
            print("  wire_messages.jsonl.gz  (全部 inner method 原始 payload，base64)")
            print("  websocket_messages_preparse.jsonl.gz (WebSocket 消息 payload，WebcastPushFrame 解析前)")
            print("  treasure_wire_watch.jsonl.gz (宝箱专项诊断；至少含 watcher 启动标记)")
            print("  schema.json             (AI/API 字段说明)")
            print("  session_ai.json         (AI/API 会话索引/摘要)")
            print("  csv\\events.csv         (人看：全部事件)")
            print("  csv\\users.csv          (人看：用户汇总)")
            print("  csv\\gifts.csv          (人看：礼物汇总)")
            print("  csv\\summary.csv        (人看：会话汇总)")
            print("  session.xlsx")
            print()
            for line in collector.human_completeness_summary():
                print(line)
            input(tr("press_enter_exit"))
            return 0

        log_connection_exception(target, exc)

        print()
        print("=" * 68)
        print(color(tr("connection_failed"), ANSI_RED + ANSI_BOLD))
        print(f"{tr('reason')}：{explain_connection_error(exc)}")
        print(f"LOG: {CONNECTION_ERROR_LOG}")
        print("=" * 68)

        while True:
            print(tr("failure_menu"))
            choice = input(tr("failure_choice")).strip()

            if choice == "1":
                print(tr("retrying"))
                break

            if choice == "2":
                print(tr("change_target"))
                target = None
                break

            if choice == "3":
                print(tr("exit"))
                return 1

        # choice 1: same target is retained; choice 2 set target=None.
        continue


def log_startup_exception(exc):
    try:
        with STARTUP_ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write("=" * 80 + "\n")
            f.write(f"[{now_iso()}]\n")
            f.write(json.dumps(safe_error(exc), ensure_ascii=False))
            f.write("\n")
    except Exception:
        pass

def main():
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        return 0
    except Exception as e:
        log_startup_exception(e)
        try:
            print(f"FATAL: {e}")
            print(f"LOG: {STARTUP_ERROR_LOG}")
            input(tr("press_enter_exit"))
        except Exception:
            input("Press Enter to exit...")
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
