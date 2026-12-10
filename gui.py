from __future__ import annotations
from worker_status import read_status, session_counters

import asyncio
import copy
import gzip
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from collections import Counter, deque
from bisect import bisect_left
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    import psutil
except Exception:
    psutil = None

import ui_preferences
import auth_session
import source_policy
import connection_log
import mca_history
import history_routes
import report_routes
import history_database
import audience_analytics
import audience_ui
import avatar_profiles
import member_projection
import member_alert_history
import member_native_runtime
import collector as core
from v3_pipeline import V3Pipeline
from gift_catalog import GiftCatalogSync, load_override_map
from moderation_engine import ENGINE as MODERATION_ENGINE

APP_VERSION = core.VERSION
HOST, PORT = "127.0.0.1", 0
INSTANCE_ID = uuid.uuid4().hex[:6].upper()
CONTROL_TOKEN = secrets.token_urlsafe(32)
BOUND_PORT = 0
HTTPD = None
BASE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
LOGS = BASE / "logs"
DATA_ROOT = core.DATA
LOGS.mkdir(parents=True, exist_ok=True)
WEB_ERROR_LOG = LOGS / f"web_gui_errors_{INSTANCE_ID}.log"
GIFT_NAME_MAP_PATH = BASE / "gift_names_ja.json"
GIFT_LEARNED_MAP_PATH = BASE / "config" / "gift_names_ja_learned.json"
GIFT_CATALOG_CACHE_PATH = BASE / "config" / "gift_catalog_ja_cache.json"
GIFT_OVERRIDE_MAP_PATH = BASE / "config" / "gift_names_ja_override.json"
RECENT_LIMIT = 5000
PROCESS_STARTED = time.time()
PROC = None
if psutil is not None:
    try:
        PROC = psutil.Process(os.getpid())
        PROC.cpu_percent(None)
    except Exception:
        PROC = None

JP_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")


def log_error(text):
    try:
        with WEB_ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().astimezone().isoformat()}]\n{text}\n\n")
    except Exception:
        pass


def _read_gift_name_map(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return {
            "by_gift_id": {k:v for k,v in (data.get("by_gift_id") or {}).items() if not re.search(r"[{}]|\ufffd|ポイント[)）]",str(v))},
            "by_english_name": {k:v for k,v in (data.get("by_english_name") or {}).items() if not re.search(r"[{}]|\ufffd|ポイント[)）]",str(v))},
        }
    except Exception:
        return {"by_gift_id": {}, "by_english_name": {}}

def _read_safe_learned_gift_name_map(path):
    """Load only realtime-learned names with auditable, gift-bound provenance."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {"by_gift_id": {}, "by_english_name": {}}

    details = data.get("details_by_gift_id") if isinstance(data, dict) else {}
    if not isinstance(details, dict):
        return {"by_gift_id": {}, "by_english_name": {}}

    unsafe = (
        "color_info", "color_name", "avg_color", "color_values", ".color.",
        "nickname", "bio", "signature", "comment", "display_id", "unique_id",
        "badge", "fan_club", "fans_club",
    )
    direct_suffixes = (
        ".gift.name", ".gift.gift_name", ".gift.display_name",
        ".gift.localized_name", ".gift.name_ja", ".gift.ja_name", ".gift.title",
    )
    display_tokens = (
        "display_text_for_audience", "display_text_for_sender",
        "display_text_for_anchor", "tray_display_text", "display_text", "gift_value",
    )

    out_id, out_en = {}, {}
    for gid, row in details.items():
        if not isinstance(row, dict):
            continue
        name = str(row.get("name_ja") or "").strip()
        source = str(row.get("source_path") or "").lower()
        if not report_routes.report_data.valid_ja(name) or not source:
            continue
        if any(tok in source for tok in unsafe):
            continue
        structurally_safe = (
            any(source.endswith(suf) for suf in direct_suffixes) or
            any(tok in source for tok in display_tokens)
        )
        if not structurally_safe:
            continue
        gid = str(gid)
        out_id[gid] = name
        en = str(row.get("english_name") or "").strip()
        if en:
            out_en[en] = name
    return {"by_gift_id": out_id, "by_english_name": out_en}

def _read_synced_gift_details(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        raw = data.get("details_by_gift_id") if isinstance(data, dict) else {}
        if not isinstance(raw, dict): raw = {}
        return {str(gid): dict(v) for gid,v in raw.items() if isinstance(v,dict) and v.get("name_ja")}
    except Exception:
        return {}

def _synced_rank(row):
    src=(str(row.get("source") or "")+" "+str(row.get("source_url") or "")).lower()
    if "manual" in src or "override" in src: return 600
    if "live studio" in src: return 550
    if "region-ja" in src: return 450
    if "tiktok-ja-locale" in src: return 500
    if "bundled seed" in src or "bundled" in src: return 400
    if "fanatomy-ja" in src: return 350
    if "community-seed" in src: return 325
    if "detail-ja" in src: return 300
    if row.get("verified"): return 250
    return 150

def _synced_label(row):
    src=(str(row.get("source") or "")+" "+str(row.get("source_url") or "")).lower()
    if "live studio" in src: return "seed"
    if "region-ja" in src: return "synced-region"
    if "tiktok-ja-locale" in src: return "synced-locale"
    if "bundled seed" in src: return "seed"
    if "fanatomy-ja" in src: return "synced-community"
    if "community-seed" in src: return "synced-community"
    if "detail-ja" in src: return "synced-detail"
    return "synced"

def load_gift_name_map():
    base=_read_gift_name_map(GIFT_NAME_MAP_PATH)
    synced=_read_synced_gift_details(GIFT_CATALOG_CACHE_PATH)
    override=_read_gift_name_map(GIFT_OVERRIDE_MAP_PATH)
    learned=_read_safe_learned_gift_name_map(GIFT_LEARNED_MAP_PATH)
    out={"by_gift_id":{},"by_english_name":{},"source_by_gift_id":{},"rank_by_gift_id":{}}

    # Built-in known names sit between ja-JP region data and detail-only data.
    for gid,v in (base["by_gift_id"] or {}).items():
        out["by_gift_id"][str(gid)]=v; out["source_by_gift_id"][str(gid)]="bundled"; out["rank_by_gift_id"][str(gid)]=350
    out["by_english_name"].update(base["by_english_name"] or {})

    for gid,row in synced.items():
        rank=_synced_rank(row); gid=str(gid); name=str(row.get("name_ja") or "").strip()
        if report_routes.report_data.valid_ja(name) and rank >= int(out["rank_by_gift_id"].get(gid,0)):
            out["by_gift_id"][gid]=name; out["source_by_gift_id"][gid]=_synced_label(row); out["rank_by_gift_id"][gid]=rank

    # Provenance-safe realtime learning is high confidence, but explicit user
    # override is absolute and must be applied last.
    for gid,v in (learned["by_gift_id"] or {}).items():
        gid=str(gid)
        # Legacy learned files may predate template validation. Do not override a trusted catalog entry.
        if gid not in out["by_gift_id"]:
            out["by_gift_id"][gid]=v; out["source_by_gift_id"][gid]="learned"; out["rank_by_gift_id"][gid]=200
    out["by_english_name"].update(learned["by_english_name"] or {})
    for gid,v in (override["by_gift_id"] or {}).items():
        gid=str(gid); out["by_gift_id"][gid]=v; out["source_by_gift_id"][gid]="override"; out["rank_by_gift_id"][gid]=1000
    out["by_english_name"].update(override["by_english_name"] or {})
    return out

GIFT_NAMES = load_gift_name_map()
GIFT_NAMES_MTIME = None

def refresh_gift_name_map_if_needed():
    global GIFT_NAMES, GIFT_NAMES_MTIME
    try:
        stamp=(GIFT_NAME_MAP_PATH.stat().st_mtime_ns if GIFT_NAME_MAP_PATH.exists() else 0,
               GIFT_CATALOG_CACHE_PATH.stat().st_mtime_ns if GIFT_CATALOG_CACHE_PATH.exists() else 0,
               GIFT_OVERRIDE_MAP_PATH.stat().st_mtime_ns if GIFT_OVERRIDE_MAP_PATH.exists() else 0,
               GIFT_LEARNED_MAP_PATH.stat().st_mtime_ns if GIFT_LEARNED_MAP_PATH.exists() else 0)
        if stamp != GIFT_NAMES_MTIME:
            GIFT_NAMES=load_gift_name_map(); GIFT_NAMES_MTIME=stamp
    except Exception:
        pass


def pick(d, *keys, default=None):
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def find_japanese_name(obj, depth=0):
    if depth > 7 or obj is None:
        return None
    if isinstance(obj, str):
        s = obj.strip()
        if s and JP_RE.search(s) and not s.startswith(("http://", "https://")) and len(s) <= 120:
            return s
        return None
    if isinstance(obj, dict):
        preferred, other = [], []
        for k, v in obj.items():
            key = str(k).lower()
            (preferred if any(x in key for x in ("name", "title", "display", "local", "ja", "jp")) else other).append(v)
        for v in preferred + other:
            found = find_japanese_name(v, depth + 1)
            if found:
                return found
        return None
    if isinstance(obj, (list, tuple)):
        for v in obj:
            found = find_japanese_name(v, depth + 1)
            if found:
                return found
    return None


def gift_display_names(gift):
    refresh_gift_name_map_if_needed()
    gift = gift if isinstance(gift, dict) else {}
    en = str(pick(gift, "name_en", "name", "gift_name", default="Gift") or "Gift")
    gid = str(pick(gift, "gift_id", "id", default="") or "")

    # Explicit user override is absolute, including over a stale name_ja stored
    # in an older session record.
    if gid and (GIFT_NAMES.get("source_by_gift_id") or {}).get(gid) == "override":
        jp = (GIFT_NAMES.get("by_gift_id") or {}).get(gid)
        if jp:
            return en, jp

    for key in ("name_ja", "ja_name", "japanese_name", "localized_name", "display_name_ja", "local_name", "i18n_name"):
        v = gift.get(key)
        if isinstance(v, str) and JP_RE.search(v):
            return en, v.strip()
    jp = GIFT_NAMES["by_gift_id"].get(gid) if gid else None
    if not jp:
        jp = GIFT_NAMES["by_english_name"].get(en)
    return en, jp


def _iso_epoch(text):
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except Exception:
        return time.time()


def _human_bytes(n):
    try:
        n = float(n or 0)
        for u in ("B", "KB", "MB", "GB", "TB"):
            if n < 1024 or u == "TB":
                return f"{n:.1f} {u}"
            n /= 1024
    except Exception:
        return "0 B"


class CollectorController:
    def __init__(self):
        self.lock = threading.RLock()
        self.read_lock = threading.Lock()
        self.thread = None
        self.loop = None
        self.collector = None
        self.target = ""
        self.status = "idle"
        self.error = ""
        self.session_dir = None
        self.clean_path = None
        self.clean_offset = 0
        self.clean_archive_complete = False
        self.canonical_generation_path = None
        self.canonical_generation_seen = ''
        self.users_path = None
        self.users_offset = 0
        self.gifts_path = None
        self.gifts_offset = 0
        self.user_profiles = {}
        self.gift_profiles = {}
        self.recent = deque(maxlen=RECENT_LIMIT)
        self.member_serial = 0
        self.member_epoch = 0
        self.member_feed = deque(maxlen=640)
        self.counts = Counter()
        self.invalid_clean_lines = 0
        self.analytics_events = []
        self.analytics_timestamps = []
        self.analytics_timestamps_sorted = True
        self.treasure_records = []
        self.tt_system_records = []
        self.user_identity_by_id = {}
        self.analytics_revision = 0
        self.analytics_cache = {}
        # Timed gift view: a lightweight window over the same analytics event stream.
        # It never opens another TikTok connection and never changes session totals.
        self.timed_gift_started_at = None
        self.timed_gift_stopped_at = None
        self.timed_gift_auto_stop_at = None
        self.timed_gift_generation = 0
        self.summary_comment_users = set()
        self.summary_gift_users = set()
        self.summary_gift_value = 0
        self.summary_like_total = 0
        self.summary_treasure_ids = set()
        self.summary_treasure_noid = 0
        self.event_times = deque()
        self.last_event_at = ""
        self._integrity_cache_at = 0.0
        self._integrity_cache_value = None
        # v3: authenticated production adapter also launches an isolated anonymous evidence source.
        # Shadow evidence never participates in the production GUI/business totals.
        self.shadow_proc = None
        self.shadow_stop_file = None
        self.shadow_manifest_file = None
        self.shadow_log_handle = None
        self.shadow_enabled_for_session = False
        self.shadow_launch_pending = False
        # v3.2: independent direct-WSS oracle powered by the whole PirateTok wheel.
        # It is isolated in its own process/site-packages and only promotes treasure
        # observations into canonical CLEAN; all direct decoded events stay diagnostic RAW.
        self.direct_proc = None
        self.direct_stop_file = None
        self.direct_manifest_file = None
        self.direct_log_handle = None
        self.direct_enabled_for_session = False
        self.direct_launch_pending = False
        # v3.17.1 active supplemental sources. These are AUTO/optional: absence or setup failure
        # must never downgrade overall health. When available they can enrich canonical
        # treasure entities with an independently observed amount.
        self.aux_sources = {}
        self._connection_last = {}
        self.v3_pipeline = None
        # Health telemetry must not depend on an open browser tab or /api/state polling.
        # This supervisor-side monitor feeds source liveness/readiness directly.
        self.v3_health_thread = None
        self.v3_health_stop = threading.Event()
        # v3.17 lifecycle: a session may end completely or hand off to a lightweight
        # HTTP-only watcher that waits for a *new* TikTok room before starting a fresh session.
        self.wait_thread = None
        self.wait_stop = threading.Event()
        self.wait_next_after_session = False
        self.wait_previous_rooms = set()
        self.wait_last_check_at = ""
        self.wait_last_reason = ""
        self.wait_last_room_id = ""
        self.last_session_rooms = set()
        self.wait_poll_seconds = 15.0

    @staticmethod
    def _kind(rec):
        """Return the GUI navigation kind.

        Schema 3.4 promotes TikTok Envelope/Portal lifecycle rows to the generic
        ``envelope`` analytical type.  The GUI intentionally keeps one familiar
        Treasure/Portal page, so both the new envelope type and legacy 3.3
        treasure_box rows map to ``treasure_box`` here.  Storage semantics remain
        untouched; this is presentation compatibility only.
        """
        if not isinstance(rec, dict):
            return "unknown"
        raw_kind = str(rec.get("kind") or "")
        if raw_kind == "emote_chat":
            return "emote_chat"
        st = rec.get("structured")
        semantic = str(st.get("type") or "") if isinstance(st, dict) else ""
        k = semantic or raw_kind or str(rec.get("type") or "unknown")
        if k in {"envelope", "portal_result"}:
            return "treasure_box"
        return k

    @staticmethod
    def _user_key(user):
        if not isinstance(user, dict):
            return ""
        return str(pick(user, "user_id", "id", "unique_id", "display_id", "nickname", default="") or "")

    @staticmethod
    def _compact(rec):
        st = rec.get("structured") if isinstance(rec, dict) else None
        if not isinstance(st, dict):
            st = rec if isinstance(rec, dict) else {}
        kind = CollectorController._kind(rec)
        semantic_type = str(st.get("type") or rec.get("kind") or kind) if isinstance(rec, dict) else kind
        user = st.get("user") if isinstance(st.get("user"), dict) else {}
        user_key = CollectorController._user_key(user)
        nickname = str(pick(user, "nickname", "display_id", "unique_id", default="—") or "—")
        level = pick(user, "user_level", default=None)
        ts_iso = str(pick(rec, "captured_at", "time", "timestamp", default="") or "")
        ts = _iso_epoch(ts_iso)
        item = {
            "ts": ts,
            "time": ts_iso,
            "captured_at": ts_iso,
            "create_time": pick(rec, "create_time", default=None),
            "collector_session_id": str(pick(rec, "collector_session_id", default="") or ""),
            "room_id": str(pick(rec, "room_id", default="") or ""),
            "msg_id": str(pick(rec, "msg_id", default="") or ""),
            "raw_event_class": str(pick(rec, "raw_event_class", default="") or ""),
            "kind": kind,
            "semantic_type": semantic_type,
            "event_subtype": str(pick(st, "event_subtype", default="") or ""),
            "user_key": user_key,
            "user": nickname,
            "nickname": nickname,
            "level": level,
            "user_id": str(pick(user, "user_id", "id", default="") or ""),
            "sec_uid": str(pick(user, "sec_uid", default="") or ""),
            "unique_id": str(pick(user, "unique_id", default="") or ""),
            "display_id": str(pick(user, "display_id", default="") or ""),
            "avatar_url": str(pick(user, "avatar_url", default="") or ""),
            "fan_club_name": str(pick(user, "fan_club_name", default="") or ""),
            "fan_club_level": pick(user, "fan_club_level", default=None),
        }
        if kind in ("comment", "emote_chat"):
            message = str(pick(st, "message", "content", default="") or "")
            emotes = st.get("emotes") if isinstance(st.get("emotes"), list) else []
            item["message"] = message
            item["original_message"] = str(pick(st, "original_message", default="") or "")
            item["emotes"] = emotes
            item["content_kind"] = str(st.get("content_kind") or "")
            item["language"] = str(st.get("language") or "")
            item["unrecognized_emote"] = bool(st.get("unrecognized_emote"))
            # Never let a pure-emote comment become an apparently empty record in exports.
            if not message.strip() and emotes:
                ids = [str(pick(e, "emote_id", "id", default="") or "") for e in emotes if isinstance(e, dict)]
                item["export_content"] = "[EMOTE: " + ", ".join(x for x in ids if x) + "]"
            else:
                item["export_content"] = message
        elif kind == "like":
            try:
                item["like_count"] = int(pick(st, "count", "like_count", default=0) or 0)
            except Exception:
                item["like_count"] = 0
            item["like_total"] = pick(st, "total", "total_like_count", default=None)
        elif kind == "gift":
            gift = st.get("gift") if isinstance(st.get("gift"), dict) else {}
            en, jp = gift_display_names(gift)
            gid = str(pick(gift, "gift_id", "id", default="") or "")
            gkey = gid or en
            try:
                qty = int(pick(gift, "quantity", "repeat_count", default=1) or 1)
            except Exception:
                qty = 1
            try:
                unit = int(pick(gift, "diamond_count", "unit_value", default=0) or 0)
            except Exception:
                unit = 0
            image_url = str(pick(gift, "image_url", "icon_url", default="") or "")
            if not image_url:
                arr = gift.get("image_urls")
                if isinstance(arr, list) and arr:
                    image_url = str(arr[0] or "")
            item.update({
                "gift_key": gkey, "gift_id": gid, "gift_en": en, "gift_ja": jp or "",
                "gift_image": image_url, "qty": qty, "unit": unit, "value": qty * unit,
            })
        elif kind == "treasure_box":
            env = st.get("envelope") if isinstance(st.get("envelope"), dict) else (st.get("treasure_box") if isinstance(st.get("treasure_box"), dict) else {})
            result = st.get("portal_result") if isinstance(st.get("portal_result"), dict) else {}
            item.update({
                "treasure_box_id": str(pick(env, "envelope_id", default="") or ""),
                "treasure_diamonds": pick(env, "diamond_count", default=None),
                "treasure_people": pick(env, "people_count", default=None),
                "treasure_unpack_at": pick(env, "unpack_at", default=None),
                "treasure_business_type": pick(env, "business_type", default=None),
                "treasure_business_kind": str(pick(env, "business_kind", default="") or ""),
                "treasure_lifecycle": str(pick(env, "lifecycle", default=st.get("event_subtype") or "") or ""),
                "treasure_total_spend_coins": pick(env, "total_spend_coins", default=None),
                "treasure_pool_coins": pick(env, "treasure_pool_coins", default=None),
                "treasure_promotion_coins": pick(env, "promotion_coins", default=None),
                "treasure_recipient_count": pick(env, "recipient_count", default=None),
                "treasure_create_at": pick(env, "create_at", default=None),
                "treasure_sender_user_id": str(pick(env, "sender_user_id", default="") or ""),
                "treasure_sender_name": str(pick(env, "sender_name", default="") or ""),
                "treasure_room_id": str(pick(env, "room_id", default="") or item.get("room_id") or ""),
                "treasure_skin_id": pick(env, "skin_id", default=None),
                "treasure_follow_show_status": pick(env, "follow_show_status", default=None),
                "treasure_display": pick(env, "display", default=None),
                "treasure_correlation": str(pick(env, "correlation", default="") or ""),
                "portal_result_message": str(pick(result, "message", default="") or ""),
                "portal_result_method": str(pick(result, "method", default="") or ""),
                "portal_payload_fingerprint": str(pick(result, "payload_fingerprint", default="") or ""),
                "portal_matched_collector_session_id": str(pick(result, "matched_collector_session_id", default="") or ""),
                "treasure_protocol_methods": env.get("protocol_methods") if isinstance(env.get("protocol_methods"), list) else [],
                "treasure_protocol_hints": env.get("protocol_hints") if isinstance(env.get("protocol_hints"), dict) else {},
            })
        elif kind == "status":
            item.update({
                "phase": st.get("phase"), "reason": st.get("reason"),
                "attempt": st.get("attempt"), "delay_seconds": st.get("delay_seconds"),
                "downtime_seconds": st.get("downtime_seconds"),
                "disconnect_count": st.get("disconnect_count"),
                "export_content": " / ".join(str(x) for x in (st.get("phase"), st.get("reason")) if x not in (None, "")),
            })
        elif kind in {"connect", "disconnect"}:
            item["export_content"] = semantic_type
            item["reason"] = st.get("reason")
        elif kind == "tt_system":
            sysinfo = st.get("system") if isinstance(st.get("system"), dict) else {}
            item.update({
                "message": str(st.get("message") or sysinfo.get("message") or ""),
                "event_subtype": str(st.get("event_subtype") or sysinfo.get("event_class") or ""),
                "system_decoded": bool(sysinfo.get("decoded", st.get("decoded", False))),
                "system_common_method": str(sysinfo.get("common_method") or ""),
            })
        return item

    def _reset_gui_cache(self, session_dir):
        self.clean_path = Path(session_dir) / "events_clean.jsonl"
        self.clean_offset = 0
        self.clean_archive_complete = False
        self.canonical_generation_path = None
        self.canonical_generation_seen = ''
        self.users_path = Path(session_dir) / "users.jsonl"
        self.users_offset = 0
        self.gifts_path = Path(session_dir) / "gifts.jsonl"
        self.gifts_offset = 0
        self.user_profiles.clear()
        self.gift_profiles.clear()
        self.recent.clear()
        self.member_feed.clear()
        self.member_serial = 0
        self.member_epoch += 1
        self.counts.clear()
        self.invalid_clean_lines = 0
        self.analytics_events.clear()
        self.analytics_timestamps.clear()
        self.analytics_timestamps_sorted = True
        self.treasure_records.clear()
        self.tt_system_records.clear()
        self.user_identity_by_id.clear()
        self.analytics_revision = 0
        self.analytics_cache.clear()
        self.timed_gift_started_at = None
        self.timed_gift_stopped_at = None
        self.timed_gift_auto_stop_at = None
        self.timed_gift_generation += 1
        self.summary_comment_users.clear()
        self.summary_gift_users.clear()
        self.summary_gift_value = 0
        self.summary_like_total = 0
        self.summary_treasure_ids.clear()
        self.summary_treasure_noid = 0
        self.event_times.clear()
        self.last_event_at = ""
        self._integrity_cache_at = 0
        self._integrity_cache_value = None

    def _reset_projection_cache_only(self):
        """Re-read canonical truth after an atomic revision rebuild.

        Timed-gift markers are intentionally preserved; only derived GUI/projected
        state is rebuilt from the current canonical file.
        """
        with self.lock:
            self.clean_offset = 0
            self.clean_archive_complete = False
            self.recent.clear()
            self.member_feed.clear()
            self.member_serial = 0
            self.member_epoch += 1
            self.counts.clear()
            self.invalid_clean_lines = 0
            self.analytics_events.clear()
            self.analytics_timestamps.clear()
            self.analytics_timestamps_sorted = True
            self.treasure_records.clear()
            self.tt_system_records.clear()
            self.user_identity_by_id.clear()
            self.analytics_revision += 1
            self.analytics_cache.clear()
            self.summary_comment_users.clear()
            self.summary_gift_users.clear()
            self.summary_gift_value = 0
            self.summary_like_total = 0
            self.summary_treasure_ids.clear()
            self.summary_treasure_noid = 0
            self.event_times.clear()
            self.last_event_at = ''
            self._integrity_cache_at = 0
            self._integrity_cache_value = None

    def _ingest_analytics(self, rec):
        item = self._compact(rec)
        if self.analytics_timestamps and item["ts"] < self.analytics_timestamps[-1]:
            self.analytics_timestamps_sorted = False
        self.analytics_timestamps.append(item["ts"])
        self.analytics_events.append(item)
        # Build a room-local identity index so Envelope sender_user_id can be resolved to
        # @unique_id/nickname even when the envelope itself only contains a display name.
        st = rec.get("structured") if isinstance(rec, dict) else None
        if not isinstance(st, dict):
            st = rec if isinstance(rec, dict) else {}
        u = st.get("user") if isinstance(st.get("user"), dict) else {}
        uid = str(pick(u, "user_id", "id", default="") or "")
        if uid:
            avatar_profiles.PROFILES.observe(uid, u.get('avatar_url') or u.get('avatar_thumb'))
            cur = self.user_identity_by_id.get(uid, {})
            for k in ("user_id", "unique_id", "display_id", "nickname", "user_level", "avatar_url"):
                v = pick(u, k, default=None)
                if v not in (None, ""):
                    cur[k] = v
            self.user_identity_by_id[uid] = cur
        if item.get("kind") == "treasure_box":
            self.treasure_records.append(rec)
        elif item.get("kind") == "tt_system":
            self.tt_system_records.append(rec)
        self.analytics_revision += 1
        self.analytics_cache.clear()
        self.event_times.append(item["ts"])
        self.last_event_at = item.get("time") or self.last_event_at
        cutoff = time.time() - 3600
        while self.event_times and self.event_times[0] < cutoff:
            self.event_times.popleft()
        if item["kind"] in ("comment", "emote_chat") and item["user_key"]:
            self.summary_comment_users.add(item["user_key"])
        elif item["kind"] == "gift":
            if item["user_key"]:
                self.summary_gift_users.add(item["user_key"])
            self.summary_gift_value += int(item.get("value") or 0)
        elif item["kind"] == "like":
            self.summary_like_total += int(item.get("like_count") or 0)
        elif item["kind"] == "treasure_box":
            box_id = str(item.get("treasure_box_id") or "").strip()
            if box_id:
                self.summary_treasure_ids.add(box_id)
            else:
                self.summary_treasure_noid += 1

    def _shadow_snapshot(self):
        proc = self.shadow_proc
        snap = {
            "enabled": bool(self.shadow_enabled_for_session), "state": "disabled",
            "connection_state": "disabled", "pid": None, "session_dir": "",
        }
        if not self.shadow_enabled_for_session:
            return snap
        snap["state"] = "starting"
        snap["connection_state"] = "starting"
        if proc is not None:
            snap["pid"] = getattr(proc, "pid", None)
            code = proc.poll()
            if code is None:
                snap["state"] = "running"
            elif code == 0:
                snap["state"] = "stopped"
                snap["connection_state"] = "stopped"
            else:
                snap["state"] = "error"
                snap["connection_state"] = "error"
                snap["exit_code"] = code
        mf = self.shadow_manifest_file
        if mf and Path(mf).exists():
            try:
                obj = read_status(mf, getattr(proc, "pid", None))
                if isinstance(obj, dict):
                    keys = (
                        "state", "connection_state", "pid", "session_dir", "error_class",
                        "attempt", "disconnect_count", "downtime_seconds", "last_connected_at",
                        "last_disconnect_at", "last_reason", "host", "profile", "last_heartbeat_at_unix",
                    )
                    snap.update({k: obj.get(k) for k in keys if obj.get(k) not in (None, "")})
                    if self.v3_pipeline is not None and snap.get("session_dir"):
                        try:
                            self.v3_pipeline.register_source("anonymous", Path(str(snap.get("session_dir"))), role="tiktoklive-6.6.6", required=True)
                        except Exception:
                            pass
            except Exception:
                pass
        if proc is not None and proc.poll() is not None:
            snap.update(state="stopped" if proc.returncode == 0 else "error",
                        connection_state="stopped" if proc.returncode == 0 else "error", exit_code=proc.returncode)
            if not snap.get("last_reason"):
                snap["last_reason"] = "Worker exited; old manifest is not a live connection"
        elif snap.get("state") in ("running", "starting") and snap.get("last_heartbeat_at_unix") and time.time()-float(snap["last_heartbeat_at_unix"])>15:
            snap.update(connection_state="reconnecting", last_reason="Worker heartbeat stale")
        return snap

    def _direct_snapshot(self):
        proc = self.direct_proc
        snap = {
            "enabled": bool(self.direct_enabled_for_session), "state": "disabled",
            "connection_state": "disabled", "pid": None, "session_dir": "",
            "library": "piratetok-live-py",
        }
        if not self.direct_enabled_for_session:
            return snap
        snap["state"] = "starting"
        snap["connection_state"] = "starting"
        if proc is not None:
            snap["pid"] = getattr(proc, "pid", None)
            code = proc.poll()
            if code is None:
                snap["state"] = "running"
            elif code == 0:
                snap["state"] = "stopped"
                snap["connection_state"] = "stopped"
            else:
                snap["state"] = "error"
                snap["connection_state"] = "error"
                snap["exit_code"] = code
        mf = self.direct_manifest_file
        if mf and Path(mf).exists():
            try:
                obj = read_status(mf, getattr(proc, "pid", None))
                if isinstance(obj, dict):
                    keys = (
                        "state", "connection_state", "pid", "session_dir", "error_class",
                        "last_reason", "last_event_at", "last_heartbeat_at_unix", "library",
                        "library_version", "room_id", "event_count", "envelope_count",
                        "amount_count", "registered_events", "handler_error_count", "last_handler_error",
                        "reconnect_count", "reconnect_attempt", "last_disconnect_at", "last_connected_at",
                        "target_1000_candidate_count", "target_1000_high_confidence_count",
                        "target_1000_context_count", "target_1000_suppressed_count", "target_1000_low_sample_count",
                        "recent_target_1000_candidates", "manifest_error_count", "last_manifest_error",
                        "recent_treasure_events", "forensics_file",
                    )
                    snap.update({k: obj.get(k) for k in keys if obj.get(k) not in (None, "")})
                    if self.v3_pipeline is not None and snap.get("session_dir"):
                        try:
                            self.v3_pipeline.register_source(
                                "direct", Path(str(snap.get("session_dir"))),
                                role="piratetok-live-py-0.2.0/direct-wss",
                                required=bool((getattr(self, "session_source_policy", {}).get("direct") or {}).get("required")),
                            )
                        except Exception:
                            pass
            except Exception:
                pass
        return snap

    def _start_direct(self, target, primary_session_dir, room_id=None):
        if not (getattr(self, "session_source_policy", {}).get("direct") or {}).get("selected", True):
            return False
        self._stop_direct(wait=False)
        root = Path(primary_session_dir) / "_direct_piratetok_data"
        stop_file = Path(primary_session_dir) / "_direct_piratetok.stop"
        manifest = Path(primary_session_dir) / "direct_piratetok.json"
        log_path = Path(primary_session_dir) / "direct_piratetok.log"
        try: stop_file.unlink(missing_ok=True)
        except Exception: pass
        env = os.environ.copy()
        env["TLC_SOURCE_MODE"] = "direct"
        env["TLC_PIRATETOK_SITE"] = str(BASE / "_runtime" / "piratetok_site")
        try:
            cookie_header = auth_session.auxiliary_cookie_header()
        except Exception:
            cookie_header = ""
        if cookie_header:
            env["TLC_PIRATETOK_COOKIES"] = cookie_header
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8:backslashreplace"
        script = BASE / "collector_direct.py"
        if not script.exists():
            raise RuntimeError("PirateTok direct worker is missing")
        self.direct_log_handle = log_path.open("ab", buffering=0)
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            sys.executable, str(script), "--target", target, "--data-root", str(root),
            "--stop-file", str(stop_file), "--manifest-file", str(manifest),
        ]
        if room_id not in (None, "", 0):
            cmd += ["--room-id", str(room_id)]
        self.direct_proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=self.direct_log_handle, stderr=subprocess.STDOUT,
            env=env, creationflags=creationflags,
        )
        self.direct_stop_file = stop_file
        self.direct_manifest_file = manifest
        self.direct_enabled_for_session = True
        connection_log.record(primary_session_dir, "direct", "starting", details={"library": "piratetok-live-py", "target": target})

    def _stop_direct(self, wait=True):
        proc = self.direct_proc
        if self.direct_stop_file is not None:
            try:
                Path(self.direct_stop_file).parent.mkdir(parents=True, exist_ok=True)
                Path(self.direct_stop_file).write_text("stop\n", encoding="ascii")
            except Exception:
                pass
        if proc is not None and wait:
            try:
                proc.wait(timeout=12)
            except Exception:
                try: proc.terminate()
                except Exception: pass
                try: proc.wait(timeout=3)
                except Exception:
                    try: proc.kill()
                    except Exception: pass
        if proc is not None and proc.poll() is not None:
            self.direct_proc = None
        if self.direct_log_handle is not None and (self.direct_proc is None or not wait):
            try: self.direct_log_handle.close()
            except Exception: pass
            if self.direct_proc is None:
                self.direct_log_handle = None

    def _aux_snapshot(self, source):
        ent = self.aux_sources.get(source) or {}
        snap = {
            "enabled": bool(ent.get("enabled")), "state": "disabled",
            "connection_state": "disabled", "pid": None, "session_dir": "",
            "library": str(ent.get("library") or source),
            "optional": not bool((getattr(self, "session_source_policy", {}).get(source) or {}).get("required")),
        }
        if not ent or not ent.get("enabled"):
            if ent.get("reason"):
                snap["last_reason"] = str(ent.get("reason"))
            return snap
        proc = ent.get("proc")
        snap["state"] = "starting"; snap["connection_state"] = "starting"
        if proc is not None:
            snap["pid"] = getattr(proc, "pid", None)
            code = proc.poll()
            if code is None:
                snap["state"] = "running"
            elif code == 0:
                snap["state"] = "stopped"; snap["connection_state"] = "stopped"
            else:
                snap["state"] = "error"; snap["connection_state"] = "error"; snap["exit_code"] = code
        mf = ent.get("manifest")
        if mf and Path(mf).exists():
            try:
                obj = read_status(mf, getattr(proc, "pid", None))
                if isinstance(obj, dict):
                    for k in (
                        "state","connection_state","pid","session_dir","error_class","last_reason",
                        "last_event_at","last_heartbeat_at_unix","library","package_version","room_id",
                        "event_count","envelope_count","amount_count","handler_error_count","last_handler_error",
                        "endpoint","reconnect_count","last_diagnostic",
                    ):
                        if obj.get(k) not in (None, ""):
                            snap[k] = obj.get(k)
                    if self.v3_pipeline is not None and snap.get("session_dir"):
                        try:
                            self.v3_pipeline.register_source(
                                source, Path(str(snap.get("session_dir"))),
                                role=str(ent.get("role") or snap.get("library") or source),
                                required=bool((getattr(self, "session_source_policy", {}).get(source) or {}).get("required")),
                            )
                        except Exception:
                            pass
            except Exception:
                pass
        if proc is not None and proc.poll() is not None:
            snap.update(state="stopped" if proc.returncode == 0 else "error",
                        connection_state="stopped" if proc.returncode == 0 else "error", exit_code=proc.returncode)
            if not snap.get("last_reason"):
                snap["last_reason"] = "Worker exited; old manifest is not a live connection"
        elif snap.get("state") in ("running", "starting") and snap.get("last_heartbeat_at_unix") and time.time()-float(snap["last_heartbeat_at_unix"])>15:
            snap.update(connection_state="reconnecting", last_reason="Worker heartbeat stale")
        return session_counters(self.session_dir, source, snap)

    def _all_aux_snapshots(self):
        return {name: self._aux_snapshot(name) for name in sorted(self.aux_sources)
                if getattr(self, "session_source_policy", {}).get(name, {}).get("selected", False)}

    def _set_aux_unavailable(self, source, library, reason):
        self.aux_sources[source] = {
            "enabled": False, "library": library, "role": library,
            "reason": str(reason or "not available"), "proc": None,
            "stop_file": None, "manifest": None, "log_handle": None,
        }

        connection_log.record(self.session_dir, source, "unavailable", reason=reason,
                              details={"library": library})

    def _record_connection_snapshot(self, source, snap):
        if not self.session_dir or not isinstance(snap, dict):
            return
        state = str(snap.get("connection_state") or snap.get("state") or "unknown")
        reason = str(snap.get("last_reason") or "")
        error = str(snap.get("error_class") or "")
        key = (state, reason, error)
        if getattr(self, "_connection_last", {}).get(source) == key:
            return
        self._connection_last[source] = key
        connection_log.record(
            self.session_dir, source, state, reason=reason, error_class=error,
            details={k: snap.get(k) for k in ("pid", "room_id", "event_count", "envelope_count", "amount_count", "library_version") if snap.get(k) not in (None, "")},
        )

    def _start_aux_node(self, source, mode, target, primary_session_dir, room_id=None):
        if not (getattr(self, "session_source_policy", {}).get(source) or {}).get("selected", False):
            return False
        node = BASE / "_runtime" / "node" / "node.exe"
        script = BASE / "node_sources" / "collector_node_source.mjs"
        module_dir = BASE / "node_sources" / "node_modules"
        if mode == "piratetok_js":
            package_name = "piratetok-live-js"
            library = "PirateTok live-js 0.1.5"
            role = "piratetok-live-js-0.1.5/decoded-events"
        else:
            package_name = "tiktok-live-connector"
            authenticated = mode == "node_connector_auth"
            library = "TikTok-Live-Connector 2.5.0" + (" authenticated" if authenticated else "")
            role = "tiktok-live-connector-2.5.0/" + ("authenticated-webcast" if authenticated else "anonymous-webcast")
        if not node.exists() or not script.exists() or not (module_dir / package_name).exists():
            self._set_aux_unavailable(source, library, "optional portable Node source is not prepared")
            return False
        root = Path(primary_session_dir) / ("_aux_" + source + "_data")
        stop_file = Path(primary_session_dir) / ("_aux_" + source + ".stop")
        manifest = Path(primary_session_dir) / ("aux_" + source + ".json")
        log_path = Path(primary_session_dir) / ("aux_" + source + ".log")
        try: stop_file.unlink(missing_ok=True)
        except Exception: pass
        log_handle = log_path.open("ab", buffering=0)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        cmd = [
            str(node), str(script), "--mode", mode, "--target", target,
            "--data-root", str(root), "--stop-file", str(stop_file),
            "--manifest-file", str(manifest),
        ]
        if room_id not in (None, "", 0):
            cmd += ["--room-id", str(room_id)]
        env = os.environ.copy(); env["NODE_NO_WARNINGS"] = "1"
        try:
            cookie_header = auth_session.auxiliary_cookie_header()
        except Exception:
            cookie_header = ""
        if cookie_header:
            env["TLC_PIRATETOK_COOKIES"] = cookie_header
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT,
            env=env, creationflags=creationflags,
        )
        self.aux_sources[source] = {
            "enabled": True, "library": library, "role": role, "proc": proc,
            "stop_file": stop_file, "manifest": manifest, "log_handle": log_handle,
        }
        if self.v3_pipeline is not None:
            try:
                self.v3_pipeline.register_source(source, root, role=role, required=False)
            except Exception:
                log_error((source.upper() + " PIPELINE REGISTER ERROR\n") + traceback.format_exc())
        connection_log.record(primary_session_dir, source, "starting", details={"library": library, "mode": mode, "target": target})
        return True

    def _start_aux_browser_dom(self, target, primary_session_dir, room_id=None):
        if not (getattr(self, "session_source_policy", {}).get("browser_dom") or {}).get("selected", False):
            return False
        source = "browser_dom"
        node = BASE / "_runtime" / "node" / "node.exe"
        script = BASE / "node_sources" / "collector_browser_dom.mjs"
        if not node.exists() or not script.exists():
            self._set_aux_unavailable(source, "Browser DOM observer", "optional portable Node source is not prepared")
            return False
        root = Path(primary_session_dir) / "_aux_browser_dom_data"
        stop_file = Path(primary_session_dir) / "_aux_browser_dom.stop"
        manifest = Path(primary_session_dir) / "aux_browser_dom.json"
        log_path = Path(primary_session_dir) / "aux_browser_dom.log"
        try: stop_file.unlink(missing_ok=True)
        except Exception: pass
        log_handle = log_path.open("ab", buffering=0)
        cmd = [str(node), str(script), "--target", target, "--data-root", str(root),
               "--stop-file", str(stop_file), "--manifest-file", str(manifest)]
        env = os.environ.copy(); env["NODE_NO_WARNINGS"] = "1"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT,
                                env=env, creationflags=creationflags)
        self.aux_sources[source] = {
            "enabled": True, "library": "Browser DOM observer", "role": "rendered-treasure-dom",
            "proc": proc, "stop_file": stop_file, "manifest": manifest, "log_handle": log_handle,
        }
        if self.v3_pipeline is not None:
            try:
                self.v3_pipeline.register_source(source, root, role="rendered-treasure-dom", required=False)
            except Exception:
                log_error("BROWSER DOM PIPELINE REGISTER ERROR\n" + traceback.format_exc())
        connection_log.record(primary_session_dir, source, "starting", details={"library": "Browser DOM observer", "target": target})
        return True

    def _start_aux_tikfinity(self, target, primary_session_dir, room_id=None):
        if not (getattr(self, "session_source_policy", {}).get("tikfinity") or {}).get("selected", False):
            return False
        source = "tikfinity"
        script = BASE / "collector_tikfinity.py"
        if not script.exists():
            self._set_aux_unavailable(source, "TikFinity Events API", "TikFinity adapter is missing")
            return False
        root = Path(primary_session_dir) / "_aux_tikfinity_data"
        stop_file = Path(primary_session_dir) / "_aux_tikfinity.stop"
        manifest = Path(primary_session_dir) / "aux_tikfinity.json"
        log_path = Path(primary_session_dir) / "aux_tikfinity.log"
        try: stop_file.unlink(missing_ok=True)
        except Exception: pass
        log_handle = log_path.open("ab", buffering=0)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        cmd = [
            sys.executable, str(script), "--target", target, "--data-root", str(root),
            "--stop-file", str(stop_file), "--manifest-file", str(manifest),
        ]
        if room_id not in (None, "", 0):
            cmd += ["--room-id", str(room_id)]
        env = os.environ.copy(); env["PYTHONUTF8"] = "1"; env["PYTHONIOENCODING"] = "utf-8:backslashreplace"
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT,
            env=env, creationflags=creationflags,
        )
        self.aux_sources[source] = {
            "enabled": True, "library": "TikFinity Events API", "role": "tikfinity-local-ws/21213",
            "proc": proc, "stop_file": stop_file, "manifest": manifest, "log_handle": log_handle,
        }
        if self.v3_pipeline is not None:
            try:
                self.v3_pipeline.register_source(source, root, role="tikfinity-local-ws/21213", required=False)
            except Exception:
                log_error("TIKFINITY PIPELINE REGISTER ERROR\n" + traceback.format_exc())
        connection_log.record(primary_session_dir, source, "starting", details={"library": "TikFinity Events API", "endpoint": "ws://127.0.0.1:21213/"})
        return True

    def _stop_aux_sources(self, wait=True):
        for source, ent in list(self.aux_sources.items()):
            stop_file = ent.get("stop_file")
            if stop_file is not None:
                try:
                    Path(stop_file).parent.mkdir(parents=True, exist_ok=True)
                    Path(stop_file).write_text("stop\n", encoding="ascii")
                except Exception:
                    pass
            proc = ent.get("proc")
            if proc is not None and wait:
                try:
                    proc.wait(timeout=10)
                except Exception:
                    try: proc.terminate()
                    except Exception: pass
                    try: proc.wait(timeout=3)
                    except Exception:
                        try: proc.kill()
                        except Exception: pass
            h = ent.get("log_handle")
            if h is not None:
                try: h.close()
                except Exception: pass
            ent["proc"] = None; ent["log_handle"] = None

    @staticmethod
    def _auth_snapshot():
        try:
            s = auth_session.status() or {}
        except Exception:
            s = {}
        acct = s.get("monitor_account") if isinstance(s.get("monitor_account"), dict) else {}
        safe_acct = {k: acct.get(k) for k in ("user_id", "sec_uid", "unique_id", "nickname", "avatar_url") if acct.get(k) not in (None, "")}
        return {
            "enabled": bool(s.get("enabled")),
            "configured": bool(s.get("configured")),
            "login_method": str(s.get("login_method") or "none"),
            "target_idc": str(s.get("target_idc") or ""),
            "monitor_account": safe_acct,
        }

    def _start_shadow(self, target, primary_session_dir, room_id=None):
        self._stop_shadow(wait=False)
        auth = auth_session.status()
        if not bool(auth.get("enabled")):
            self.shadow_enabled_for_session = False
            return
        root = Path(primary_session_dir) / "_shadow_anonymous_data"
        cfg = Path(primary_session_dir) / "_shadow_anonymous_config"
        stop_file = Path(primary_session_dir) / "_shadow_anonymous.stop"
        manifest = Path(primary_session_dir) / "shadow_anonymous.json"
        log_path = Path(primary_session_dir) / "shadow_anonymous.log"
        for q in (stop_file,):
            try: q.unlink(missing_ok=True)
            except Exception: pass
        env = os.environ.copy()
        env["TLC_FORCE_ANONYMOUS"] = "1"
        env["TLC_SOURCE_MODE"] = "anonymous"
        env["TLC_DATA_ROOT"] = str(root)
        env["TLC_CONFIG_ROOT"] = str(cfg)
        env["TLC_SHADOW_MODE"] = "1"
        env["TLC_SHADOW_QUIET"] = "1"
        # Force a Unicode-safe redirected stream on Japanese Windows.
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8:backslashreplace"
        for key in ("TLC_TIKTOK_AUTH_ENABLED", "TLC_TIKTOK_SESSIONID", "TLC_TIKTOK_TARGET_IDC", "WHITELIST_AUTHENTICATED_SESSION_ID_HOST"):
            env.pop(key, None)
        script = BASE / "collector_shadow.py"
        if not script.exists():
            raise RuntimeError("anonymous shadow worker is missing")
        self.shadow_log_handle = log_path.open("ab", buffering=0)
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            sys.executable, str(script), "--target", target, "--data-root", str(root),
            "--config-root", str(cfg), "--stop-file", str(stop_file), "--manifest-file", str(manifest),
        ]
        if room_id not in (None, "", 0):
            cmd += ["--room-id", str(room_id)]
        self.shadow_proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=self.shadow_log_handle, stderr=subprocess.STDOUT,
            env=env, creationflags=creationflags
        )
        self.shadow_stop_file = stop_file
        self.shadow_manifest_file = manifest
        self.shadow_enabled_for_session = True

    def _recover_worker(self, source, snap, collector):
        if collector.stop_requested or self.v3_health_stop.is_set():
            return
        if str(getattr(collector, "end_reason", "") or "") == "live_ended":
            return
        terminal_reason = str(snap.get("last_reason") or "").lower()
        terminal_state = str(snap.get("connection_state") or snap.get("state") or "").lower()
        if terminal_state in {"ended", "stopped", "unavailable"} or "live_ended" in terminal_reason:
            return
        # Only the anonymous shadow is watchdog-restarted here. Optional all-channel
        # workers own their reconnect loops; the supervisor must not kill them merely
        # because their event stream is quiet.
        if source != "anonymous":
            return
        proc = self.shadow_proc
        if proc is None:
            return
        now = time.time()
        clocks = getattr(self, "_worker_recovery_clocks", {})
        self._worker_recovery_clocks = clocks
        last = clocks.setdefault(source, now)
        missing = getattr(self, "_worker_missing_since", {})
        self._worker_missing_since = missing
        identity = (source, getattr(proc, "pid", None))
        if snap.get("last_heartbeat_at_unix"):
            missing.pop(identity, None)
            hb = float(snap["last_heartbeat_at_unix"])
        else:
            # Unknown means unknown, not "last successful restart many hours ago".
            hb = missing.setdefault(identity, now)
        if now-last < 30 or (proc.poll() is None and now-hb < 45):
            return
        clocks[source] = now
        connection_log.record(collector.session_dir, source, "watchdog_restart",
                              details={"heartbeat_age":now-hb,"exit_code":proc.poll()})
        if proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait(timeout=3)
        if self.shadow_log_handle:
            self.shadow_log_handle.close()
        restart_room_id = getattr(collector, "room_id", None)
        if restart_room_id not in (None, "", 0):
            self._start_shadow(collector.target, collector.session_dir, room_id=restart_room_id)
        else:
            self._start_shadow(collector.target, collector.session_dir)

    def _start_v3_health_monitor(self, collector, pipeline, auth_enabled):
        """Feed source-health snapshots independently of the browser/GUI poll loop."""
        self._stop_v3_health_monitor(wait=True)
        self.v3_health_stop.clear()
        primary_source = "authenticated" if auth_enabled else "anonymous"

        def _run():
            while not self.v3_health_stop.wait(1.0):
                try:
                    with self.lock:
                        status = str(self.status or "")
                        same_collector = self.collector is collector
                    if not same_collector:
                        continue
                    try:
                        primary = dict(collector.connection_snapshot() or {})
                    except Exception as exc:
                        primary = {
                            "state": "error", "connection_state": "error",
                            "error_class": type(exc).__name__, "last_reason": str(exc),
                        }
                    primary.setdefault("state", status)
                    primary.setdefault("connection_state", primary.get("state") or status)
                    # This heartbeat means the supervisor can still interrogate the worker.
                    # Stream progress itself is independently checked by dual-source coverage.
                    primary["last_heartbeat_at_unix"] = time.time()
                    pipeline.report_source_state(primary_source, primary)
                    self._record_connection_snapshot(primary_source, primary)

                    if auth_enabled:
                        shadow = self._shadow_snapshot()
                        if shadow.get("enabled"):
                            pipeline.report_source_state("anonymous", shadow)
                            self._record_connection_snapshot("anonymous", shadow)
                            self._recover_worker("anonymous", shadow, collector)
                    direct = self._direct_snapshot()
                    if direct.get("enabled"):
                        pipeline.report_source_state("direct", direct)
                        self._record_connection_snapshot("direct", direct)
                    for aux_name, aux_snap in self._all_aux_snapshots().items():
                        if aux_snap.get("enabled"):
                            pipeline.report_source_state(aux_name, aux_snap)
                            self._record_connection_snapshot(aux_name, aux_snap)
                except Exception:
                    log_error("V3 HEALTH MONITOR ERROR\n" + traceback.format_exc())

        self.v3_health_thread = threading.Thread(
            target=_run, name="tlc-v3-health-monitor", daemon=True
        )
        self.v3_health_thread.start()

    def _stop_v3_health_monitor(self, wait=True):
        self.v3_health_stop.set()
        thread = self.v3_health_thread
        if wait and thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=3.0)
            except Exception:
                pass
        if thread is None or not thread.is_alive():
            self.v3_health_thread = None

    def _stop_shadow(self, wait=True):
        proc = self.shadow_proc
        if self.shadow_stop_file is not None:
            try:
                Path(self.shadow_stop_file).parent.mkdir(parents=True, exist_ok=True)
                Path(self.shadow_stop_file).write_text("stop\n", encoding="ascii")
            except Exception:
                pass
        if proc is not None and wait:
            try:
                proc.wait(timeout=12)
            except Exception:
                try: proc.terminate()
                except Exception: pass
                try: proc.wait(timeout=3)
                except Exception:
                    try: proc.kill()
                    except Exception: pass
        if proc is not None and proc.poll() is not None:
            self.shadow_proc = None
        if self.shadow_log_handle is not None and (self.shadow_proc is None or not wait):
            try: self.shadow_log_handle.close()
            except Exception: pass
            if self.shadow_proc is None:
                self.shadow_log_handle = None

    def snapshot(self):
        with self.lock:
            status = self.status
            reconnect = {}
            c = self.collector
            if c is not None:
                try:
                    reconnect = c.connection_snapshot()
                    if status not in {"stopping", "stopping_wait_next", "waiting_next", "starting_next", "ended", "stopped", "error"}:
                        status = reconnect.get("state") or status
                except Exception:
                    pass
            shadow = self._shadow_snapshot()
            direct = self._direct_snapshot()
            aux_sources = self._all_aux_snapshots()
            auth = self._auth_snapshot()
            v3 = {}
            if self.v3_pipeline is not None:
                try:
                    primary_source = "authenticated" if auth.get("enabled") else "anonymous"
                    primary_state = dict(reconnect or {})
                    primary_state.setdefault("state", status)
                    primary_state.setdefault("connection_state", status)
                    primary_state["last_heartbeat_at_unix"] = time.time()
                    self.v3_pipeline.report_source_state(primary_source, primary_state)
                    if shadow.get("enabled"):
                        self.v3_pipeline.report_source_state("anonymous", shadow)
                    if direct.get("enabled"):
                        self.v3_pipeline.report_source_state("direct", direct)
                    for aux_name, aux_snap in aux_sources.items():
                        if aux_snap.get("enabled"):
                            self.v3_pipeline.report_source_state(aux_name, aux_snap)
                    v3 = self.v3_pipeline.snapshot()
                except Exception:
                    log_error("V3 SNAPSHOT ERROR\n" + traceback.format_exc())
            return {
                "status": status,
                "target": self.target,
                "error": self.error,
                "session_dir": str(self.session_dir or ""),
                "alive": bool(self.thread and self.thread.is_alive()),
                "reconnect": reconnect,
                "shadow": shadow,
                "direct": direct,
                "aux_sources": aux_sources,
                "auth": auth,
                "v3": v3,
                "next_live": {
                    "waiting": self.status == "waiting_next",
                    "previous_room_ids": sorted(self.wait_previous_rooms),
                    "last_check_at": self.wait_last_check_at,
                    "last_reason": self.wait_last_reason,
                    "last_room_id": self.wait_last_room_id,
                    "last_session_room_ids": sorted(self.last_session_rooms),
                },
            }

    @staticmethod
    def normalize(text):
        text = (text or "").strip()
        if "/@" in text:
            try:
                text = "@" + text.split("/@", 1)[1].split("/", 1)[0].split("?", 1)[0]
            except Exception:
                pass
        if text and not text.startswith("@"):
            text = "@" + text
        return text

    def _signal_all_worker_stops(self):
        """Signal every sidecar first; blocking termination remains in final cleanup."""
        for sf in [self.shadow_stop_file, self.direct_stop_file]:
            if sf is not None:
                try:
                    Path(sf).parent.mkdir(parents=True, exist_ok=True)
                    Path(sf).write_text("stop\n", encoding="ascii")
                except Exception:
                    pass
        for ent in list(self.aux_sources.values()):
            sf = ent.get("stop_file") if isinstance(ent, dict) else None
            if sf is not None:
                try:
                    Path(sf).parent.mkdir(parents=True, exist_ok=True)
                    Path(sf).write_text("stop\n", encoding="ascii")
                except Exception:
                    pass

    def _stop_waiter(self, wait=True):
        self.wait_stop.set()
        t = self.wait_thread
        if wait and t is not None and t is not threading.current_thread():
            try:
                t.join(timeout=3.0)
            except Exception:
                pass
        if t is None or not t.is_alive() or t is threading.current_thread():
            if t is not threading.current_thread():
                self.wait_thread = None

    def _enter_waiting_next(self, target, previous_rooms):
        previous = {str(x) for x in (previous_rooms or []) if x not in (None, "", 0)}
        self._stop_waiter(wait=True)
        self.wait_stop.clear()
        with self.lock:
            self.wait_previous_rooms = previous
            self.wait_last_reason = "waiting for a new LIVE room"
            self.wait_last_room_id = ""
            self.status = "waiting_next"

        def _watch():
            # Poll gently. This is intentionally not a reconnect loop: no WebSocket,
            # no session directory, no sidecars, and no retries against an ended room.
            while not self.wait_stop.wait(max(0.05, float(self.wait_poll_seconds))):
                try:
                    result = asyncio.run(core.probe_live_room(target))
                    room = str(result.get("room_id") or "")
                    live = bool(result.get("live"))
                    with self.lock:
                        self.wait_last_check_at = datetime.now().astimezone().isoformat(timespec="seconds")
                        self.wait_last_room_id = room
                        self.wait_last_reason = str(result.get("reason") or ("live" if live else "offline"))
                    if live and room and room not in previous:
                        with self.lock:
                            if self.wait_stop.is_set():
                                return
                            self.status = "starting_next"
                            self.wait_last_reason = f"new room detected: {room}"
                        self.wait_stop.set()
                        # The old collection thread has already completed before this
                        # watcher is started; start() therefore creates a fresh session.
                        self.start(target)
                        return
                except Exception as exc:
                    with self.lock:
                        self.wait_last_check_at = datetime.now().astimezone().isoformat(timespec="seconds")
                        self.wait_last_reason = f"probe {type(exc).__name__}: {exc}"[:1000]
            with self.lock:
                if self.status == "waiting_next":
                    self.status = "stopped"

        self.wait_thread = threading.Thread(target=_watch, name="tlc-next-live-watcher", daemon=True)
        self.wait_thread.start()

    def start(self, target):
        target = self.normalize(target)
        if not target:
            raise ValueError("请输入 @用户名 或 TikTok LIVE URL")
        # Manual start or watcher handoff cancels any older wait generation.
        self._stop_waiter(wait=False)
        with self.read_lock, self.lock:
            if self.thread and self.thread.is_alive() and self.thread is not threading.current_thread():
                raise RuntimeError("当前已有采集任务正在运行")
            self.wait_next_after_session = False
            self.target = target
            self.status = "starting"
            self.error = ""
            self.session_dir = None
            self.clean_path = None
            self._reset_gui_cache(BASE)
            self.clean_path = None
            self.shadow_enabled_for_session = False
            self.shadow_launch_pending = False
            self.shadow_manifest_file = None
            self.shadow_stop_file = None
            self.direct_enabled_for_session = False
            self.direct_launch_pending = False
            self.direct_manifest_file = None
            self.direct_stop_file = None
            self._stop_aux_sources(wait=False)
            self.aux_sources = {}
            self._connection_last = {}
            self.v3_pipeline = None
            self._stop_v3_health_monitor(wait=True)
            self.v3_health_stop.clear()
            self.thread = threading.Thread(target=self._thread_main, args=(target,), daemon=True)
            self.thread.start()

    def _thread_main(self, target):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self.lock:
            self.loop = loop
        try:
            c = core.Collector(target)
            auth_enabled = bool(auth_session.status().get("enabled"))
            preferred_source = "anonymous"
            primary_source = "authenticated" if auth_enabled else "anonymous"
            # PirateTok direct-WSS is an optional independent observer. Coverage and core
            # health remain AUTH/ANON-based; DIRECT may enrich treasure amount evidence
            # but its absence must not turn a usable session unhealthy.
            self.session_source_policy = source_policy.load(auth_enabled)
            expected_sources = source_policy.expected_sources(self.session_source_policy)
            if preferred_source not in expected_sources:
                expected_sources.insert(0, preferred_source)
            pipeline = V3Pipeline(c.session_dir, preferred_source=preferred_source, expected_sources=expected_sources)
            pipeline.register_source(primary_source, c.session_dir, role="tiktoklive-6.6.6", required=True)
            pipeline.start()
            with self.lock:
                self.v3_pipeline = pipeline
            # v3 keeps the proven primary transport and launches the anonymous route only
            # after the authenticated route is connected; canonical correlation happens
            # independently and never blocks capture.
            # Wait for the production route to be genuinely connected, then launch the
            # evidence-only anonymous worker with the already-resolved room_id.
            def _primary_connected(room_id):
                if room_id in (None, "", 0):
                    return
                with self.lock:
                    if not self.direct_enabled_for_session and not self.direct_launch_pending:
                        self.direct_launch_pending = True
                        launch_direct = True
                    else:
                        launch_direct = False
                    if auth_enabled and not self.shadow_enabled_for_session and not self.shadow_launch_pending:
                        self.shadow_launch_pending = True
                        launch_shadow = True
                    else:
                        launch_shadow = False

                def _launch_sources_later():
                    try:
                        time.sleep(2.0)
                        with self.lock:
                            if self.collector is not c or c.stop_requested:
                                return
                        if launch_direct:
                            try:
                                self._start_direct(target, c.session_dir, room_id=room_id)
                            except Exception:
                                log_error("DIRECT START ERROR\n" + traceback.format_exc())
                                self.direct_enabled_for_session = False
                        if launch_shadow:
                            try:
                                self._start_shadow(target, c.session_dir, room_id=room_id)
                            except Exception:
                                log_error("SHADOW START ERROR\n" + traceback.format_exc())
                                self.shadow_enabled_for_session = False
                        # v3.15 ALL_CHANNELS: launch every historically useful independent
                        # observer in parallel. Every supplemental route is optional and one
                        # route failing must never stop AUTH/ANON/DIRECT or another observer.
                        for source_name, mode_name, label in (
                            ("piratetok_js", "piratetok_js", "PirateTok live-js 0.1.5"),
                            ("node_connector", "node_connector", "TikTok-Live-Connector 2.5.0"),
                        ):
                            try:
                                self._start_aux_node(source_name, mode_name, target, c.session_dir, room_id=room_id)
                            except Exception:
                                log_error((source_name.upper() + " START ERROR\n") + traceback.format_exc())
                                self._set_aux_unavailable(source_name, label, "start failed")
                        if auth_enabled:
                            try:
                                self._start_aux_node("node_connector_auth", "node_connector_auth", target, c.session_dir, room_id=room_id)
                            except Exception:
                                log_error("AUTHENTICATED NODE CONNECTOR START ERROR\n" + traceback.format_exc())
                                self._set_aux_unavailable("node_connector_auth", "TikTok-Live-Connector 2.5.0 authenticated", "start failed")
                        try:
                            self._start_aux_browser_dom(target, c.session_dir, room_id=room_id)
                        except Exception:
                            log_error("BROWSER DOM START ERROR\n" + traceback.format_exc())
                            self._set_aux_unavailable("browser_dom", "Browser DOM observer", "start failed")
                        try:
                            self._start_aux_tikfinity(target, c.session_dir, room_id=room_id)
                        except Exception:
                            log_error("TIKFINITY START ERROR\n" + traceback.format_exc())
                            self._set_aux_unavailable("tikfinity", "TikFinity Events API", "start failed")
                    finally:
                        with self.lock:
                            if launch_direct:
                                self.direct_launch_pending = False
                            if launch_shadow:
                                self.shadow_launch_pending = False

                if launch_direct or launch_shadow:
                    threading.Thread(target=_launch_sources_later, daemon=True).start()

            c.on_connected_callback = _primary_connected
            with self.read_lock, self.lock:
                self.collector = c
                self.session_dir = c.session_dir
                connection_log.record(self.session_dir, primary_source, "starting", details={"target": target, "auth_enabled": auth_enabled})
                self.status = "running"
                self._reset_gui_cache(c.session_dir)
                # v3 GUI consumes the deterministic canonical projection. Reference
                # tables still come from the preferred source session.
                self.clean_path = pipeline.canonical_path
                self.canonical_generation_path = pipeline.generation_path
                try:
                    self.canonical_generation_seen = pipeline.generation_path.read_text(encoding='ascii').strip()
                except Exception:
                    self.canonical_generation_seen = ''
            # Start anonymous before AUTH connection/signing succeeds.
            if auth_enabled and not self.shadow_enabled_for_session:
                self._start_shadow(target, c.session_dir)
            # Supplemental sources must wait for the real room_id from ConnectEvent.
            # Starting them with None was the root cause of duplicate treasure entities
            # whose DIRECT copy had an empty room_id.
            self._start_v3_health_monitor(c, pipeline, auth_enabled)
            auth_failed = False
            try:
                loop.run_until_complete(c.run())
            except Exception:
                if not auth_enabled:
                    raise
                auth_failed = True
                log_error("AUTH ENDED; anonymous capture retained\n" + traceback.format_exc())
            if getattr(c, "end_reason", None) == "live_ended":
                # LIVE ended is terminal for this room. Do not let sidecars/watchdogs
                # reinterpret it as a reconnectable socket failure.
                self._signal_all_worker_stops()
            elif auth_failed and not c.stop_requested:
                # AUTH can fail while anonymous still carries the session. Retain it,
                # but never forever: the health worker can surface the degradation.
                async def retain_anonymous():
                    deadline = time.monotonic() + 120.0
                    while auth_enabled and not c.stop_requested and time.monotonic() < deadline:
                        shadow = self._shadow_snapshot()
                        if shadow.get('last_reason') == 'live_ended' or shadow.get('connection_state') in {'ended','stopped'}:
                            break
                        await asyncio.sleep(0.5)
                loop.run_until_complete(retain_anonymous())
            with self.lock:
                if self.status != "error":
                    self.status = "ended" if getattr(c, "end_reason", None) == "live_ended" else "stopped"
        except Exception:
            tb = traceback.format_exc()
            log_error(tb)
            with self.lock:
                self.error = tb
                self.status = "error"
        finally:
            try:
                self._stop_v3_health_monitor(wait=True)
            except Exception:
                log_error("V3 HEALTH MONITOR STOP ERROR\n" + traceback.format_exc())
            try:
                self._stop_shadow(wait=True)
            except Exception:
                log_error("SHADOW STOP ERROR\n" + traceback.format_exc())
            try:
                self._stop_direct(wait=True)
            except Exception:
                log_error("DIRECT STOP ERROR\n" + traceback.format_exc())
            try:
                self._stop_aux_sources(wait=True)
            except Exception:
                log_error("AUX SOURCES STOP ERROR\n" + traceback.format_exc())
            try:
                if self.v3_pipeline is not None:
                    self.v3_pipeline.stop(wait=True)
            except Exception:
                log_error("V3 PIPELINE STOP ERROR\n" + traceback.format_exc())
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                log_error(traceback.format_exc())
            try:
                loop.close()
            except Exception:
                pass
            try:
                room_model = c.room_model_snapshot() if 'c' in locals() and c is not None else {}
                previous_rooms = room_model.get("room_ids") or []
                if not previous_rooms and 'c' in locals() and c is not None and getattr(c, "room_id", None):
                    previous_rooms = [str(c.room_id)]
            except Exception:
                previous_rooms = []
            with self.lock:
                self.last_session_rooms = {str(x) for x in previous_rooms if x not in (None, "", 0)}
                handoff = bool(self.wait_next_after_session)
                self.wait_next_after_session = False
                self.loop = None
                self.collector = None
            if handoff:
                self._enter_waiting_next(target, self.last_session_rooms)

    def stop(self, mode="full"):
        mode = str(mode or "full").strip().lower()
        if mode not in {"full", "wait_next"}:
            raise ValueError("stop mode must be full or wait_next")
        enter_wait = None
        with self.lock:
            loop = self.loop
            c = self.collector
            if loop is None or c is None:
                if mode == "full":
                    self.wait_next_after_session = False
                    self._stop_waiter(wait=False)
                    self.status = "stopped"
                else:
                    # A LIVE may have ended before the operator clicks. Preserve the
                    # just-finished room identity so "wait next" is still available.
                    enter_wait = (self.target, set(self.last_session_rooms or self.wait_previous_rooms))
            else:
                self.wait_next_after_session = (mode == "wait_next")
                self.status = "stopping_wait_next" if mode == "wait_next" else "stopping"
        if enter_wait is not None:
            self._enter_waiting_next(*enter_wait)
            return
        if loop is None or c is None:
            return

        async def _stop():
            try:
                c.request_stop()
                if getattr(c, "client", None) is not None:
                    await c.client.disconnect()
            except Exception:
                log_error(traceback.format_exc())
        try:
            self._signal_all_worker_stops()
            asyncio.run_coroutine_threadsafe(_stop(), loop)
        except Exception:
            log_error(traceback.format_exc())

    @staticmethod
    def _expand_user_profile(key, p):
        p = p if isinstance(p, dict) else {}
        return {
            "user_id": p.get("id") or key,
            "sec_uid": p.get("s"),
            "unique_id": p.get("uid"),
            "display_id": p.get("d"),
            "nickname": p.get("n") or p.get("d") or p.get("uid") or key,
            "verified": bool(p.get("ver")),
            "user_level": p.get("lv"),
            "avatar_url": p.get("av"),
            "fan_club_name": p.get("fc"),
            "fan_club_level": p.get("fcl"),
            "following_count": p.get("fg"),
            "follower_count": p.get("fr"),
            "is_moderator": bool(p.get("mod")),
            "is_subscriber": bool(p.get("sub")),
        }

    @staticmethod
    def _expand_gift_profile(key, p):
        p = p if isinstance(p, dict) else {}
        return {
            "gift_id": p.get("id") or key,
            "name": p.get("n") or p.get("en") or "Gift",
            "name_en": p.get("en") or p.get("n") or "Gift",
            "name_ja": p.get("ja"),
            "catalog_name": p.get("cat"),
            "display_name": p.get("dn"),
            "localization_key": p.get("lk"),
            "name_source": p.get("src"),
            "diamond_count": p.get("v"),
            "image_url": p.get("img"),
            "icon_url": p.get("img"),
            "image_urls": [p.get("img")] if p.get("img") else [],
        }

    def _update_reference_file(self, path, offset, key_field, target):
        if not path or not path.exists():
            return offset
        try:
            size = path.stat().st_size
            if size < offset:
                offset = 0
                target.clear()
            with path.open("rb") as f:
                f.seek(offset)
                while True:
                    line = f.readline()
                    if not line:
                        break
                    # A writer may have flushed only a prefix of its JSONL row.
                    # Leave the offset unchanged until the newline is visible.
                    if not line.endswith(b"\n"):
                        break
                    next_offset = f.tell()
                    try:
                        row = json.loads(line.decode("utf-8", "replace"))
                        key = str(row.get(key_field) or "")
                        if key:
                            target[key] = row.get("p") if isinstance(row.get("p"), dict) else {}
                    except Exception:
                        pass
                    offset = next_offset
        except Exception:
            log_error(traceback.format_exc())
        return offset

    def _update_reference_tables(self):
        self.users_offset = self._update_reference_file(self.users_path, self.users_offset, "u", self.user_profiles)
        self.gifts_offset = self._update_reference_file(self.gifts_path, self.gifts_offset, "g", self.gift_profiles)

    def _hydrate_compact(self, row):
        if not isinstance(row, dict) or "structured" in row or "k" not in row:
            return row
        kind = str(row.get("k") or "unknown")
        t_ms = row.get("t")
        try:
            captured = datetime.fromtimestamp(float(t_ms) / 1000.0).astimezone().isoformat(timespec="milliseconds")
        except Exception:
            captured = ""
        st = {"type": "comment" if kind == "emote_chat" else kind}
        uk = str(row.get("u") or "")
        if uk:
            st["user"] = self._expand_user_profile(uk, self.user_profiles.get(uk) or {})
        if kind in ("comment", "emote_chat"):
            msg = str(row.get("m") or "")
            st.update({
                "event_subtype": kind,
                "message": msg,
                "original_message": msg,
                "language": row.get("l"),
                "emotes": [
                    {"emote_id": e.get("id"), "name": e.get("n"), "image_url": e.get("i"), "image_urls": [e.get("i")] if e.get("i") else []}
                    for e in (row.get("e") or []) if isinstance(e, dict)
                ],
                "content_kind": row.get("ck") or ("emote" if row.get("e") else "text"),
                "unrecognized_emote": bool(row.get("ue")),
            })
        elif kind == "gift":
            gk = str(row.get("g") or "")
            gift = self._expand_gift_profile(gk, self.gift_profiles.get(gk) or {})
            gift["quantity"] = int(row.get("q") or 1)
            st["gift"] = gift
        elif kind == "like":
            st["count"] = row.get("c") or 0
            st["total"] = row.get("n")
        elif kind == "connect":
            st["unique_id"] = self.target
            st["room_id"] = row.get("room")
        elif kind == "status":
            st["phase"] = row.get("phase")
            st["reason"] = row.get("reason")
            st["attempt"] = row.get("attempt")
            st["delay_seconds"] = row.get("delay")
            st["downtime_seconds"] = row.get("down")
            st["disconnect_count"] = row.get("dc")
        return {
            "schema_version": "4.0", "collector_version": APP_VERSION,
            "captured_at": captured, "target": self.target,
            "msg_id": row.get("id"), "create_time": row.get("ct"),
            "kind": kind, "structured": st,
        }

    def update_gui_cache(self):
        # ThreadingHTTPServer can serve /api/state and /api/analytics concurrently.
        # Serialize the incremental file reader so the same byte range is never ingested twice.
        with self.read_lock:
            with self.lock:
                path = self.clean_path
                offset = self.clean_offset
            if not path:
                return
            # Late cross-source evidence can revise an already-emitted canonical event.
            # The v3 pipeline atomically rebuilds the projection and increments a tiny
            # generation marker. Detect it explicitly; file size alone is insufficient
            # because a replacement can be the same size or larger.
            gen_path = self.canonical_generation_path
            if gen_path is not None:
                try:
                    current_gen = gen_path.read_text(encoding='ascii').strip()
                except Exception:
                    current_gen = ''
                if current_gen and current_gen != self.canonical_generation_seen:
                    self.canonical_generation_seen = current_gen
                    self._reset_projection_cache_only()
                    offset = 0
            try:
                archived = False
                try:
                    f = path.open("rb")
                except FileNotFoundError:
                    archive = Path(str(path) + ".gz")
                    if self.clean_archive_complete or not archive.exists():
                        return
                    f = gzip.open(archive, "rb")
                    archived = True
                with f:
                    if not archived and os.fstat(f.fileno()).st_size < offset:
                        self._reset_projection_cache_only()
                        offset = 0
                    self._update_reference_tables()
                    f.seek(offset)
                    while True:
                        line = f.readline()
                        if not line:
                            if archived:
                                self.clean_archive_complete = True
                            break
                        if not line.endswith(b"\n"):
                            break
                        next_offset = f.tell()
                        try:
                            rec = self._hydrate_compact(json.loads(line.decode("utf-8", "replace")))
                            if not isinstance(rec, dict):
                                raise ValueError("CLEAN record must be an object")
                        except Exception:
                            with self.lock:
                                self.invalid_clean_lines += 1
                                self.clean_offset = next_offset
                            continue
                        with self.lock:
                            self.recent.append(rec)
                            projected = member_projection.slim_event(rec)
                            if projected is not None:
                                self.member_serial += 1
                                projected["seq"] = self.member_serial
                                self.member_feed.append(projected)
                            self.counts[self._kind(rec)] += 1
                            self._ingest_analytics(rec)
                            self.clean_offset = next_offset
            except Exception:
                log_error(traceback.format_exc())

    def gui_data(self):
        self.update_gui_cache()
        with self.lock:
            records = list(self.recent)
            counts = dict(self.counts)
            truncated = sum(self.counts.values()) > len(self.recent)
            invalid = self.invalid_clean_lines
        return records, counts, truncated, invalid

    def _enrich_treasure_record(self, rec):
        out = copy.deepcopy(rec)
        st = out.get("structured") if isinstance(out, dict) else None
        if not isinstance(st, dict):
            return out
        box = st.get("envelope") if isinstance(st.get("envelope"), dict) else (st.get("treasure_box") if isinstance(st.get("treasure_box"), dict) else {})
        user = st.get("user") if isinstance(st.get("user"), dict) else {}
        uid = str(pick(box, "sender_user_id", default="") or pick(user, "user_id", default="") or "")
        resolved = self.user_identity_by_id.get(uid, {}) if uid else {}
        if uid:
            merged = dict(user)
            for k, v in resolved.items():
                if v not in (None, ""):
                    merged[k] = v
            merged.setdefault("user_id", uid)
            st["user"] = merged
        return out

    def _attach_treasure_forensics(self, records):
        """Attach compact v3.14 diagnostics to presentation copies only.

        Temporal exact-1000 candidates are evidence pointers, never analytical amounts.
        """
        diag_by_id = {}
        try:
            if self.session_dir:
                path = Path(self.session_dir) / "treasure_diagnostics_latest.json"
                if path.exists():
                    obj = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(obj, dict) and isinstance(obj.get("by_envelope_id"), dict):
                        diag_by_id = obj.get("by_envelope_id") or {}
        except Exception:
            diag_by_id = {}

        direct_candidates = []
        try:
            ds = self._direct_snapshot()
            direct_candidates = list(ds.get("recent_target_1000_candidates") or [])
        except Exception:
            direct_candidates = []

        def ts(v):
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
            except Exception:
                return None

        for rec in records:
            st = rec.get("structured") if isinstance(rec, dict) else None
            if not isinstance(st, dict):
                continue
            box = st.get("envelope") if isinstance(st.get("envelope"), dict) else (st.get("treasure_box") if isinstance(st.get("treasure_box"), dict) else None)
            if not isinstance(box, dict):
                continue
            eid = str(box.get("envelope_id") or "")
            diag = copy.deepcopy(diag_by_id.get(eid) or {}) if eid else {}
            rt = ts(rec.get("captured_at"))
            nearby = []
            if rt is not None:
                for c in direct_candidates:
                    ct = ts(c.get("captured_at")) if isinstance(c, dict) else None
                    if ct is not None and abs(ct - rt) <= 45.0:
                        x = copy.deepcopy(c)
                        x["seconds_from_treasure_row"] = round(ct - rt, 3)
                        nearby.append(x)
            if nearby:
                diag["piratetok_temporal_1000_candidates"] = nearby[-8:]
            if diag:
                diag["warning"] = "Forensic candidates only. Never treat temporal exact-1000 hits as treasure amount without mapped positive Envelope evidence."
                box["_forensics"] = diag
                # Keep both aliases consistent because some rows carry both dictionaries.
                other = st.get("treasure_box") if box is st.get("envelope") else st.get("envelope")
                if isinstance(other, dict):
                    other["_forensics"] = copy.deepcopy(diag)
        return records

    def treasure_data(self):
        self.update_gui_cache()
        with self.lock:
            records = [self._enrich_treasure_record(r) for r in self.treasure_records]

        # Canonical projection is append-only from the GUI's point of view.  If DIRECT or
        # another source supplies a treasure amount after the first row was already read,
        # V3 correctly updates SQLite/entity truth and rebuilds the projection file, but the
        # GUI tail cursor would otherwise keep showing the stale amount-less row forever.
        # Reconcile the page with entity truth on every treasure-page read.
        try:
            pipeline = self.v3_pipeline
            store = getattr(pipeline, 'store', None) if pipeline is not None else None
            entities = store.list_entities('treasure_box') if store is not None else []
        except Exception:
            entities = []
        if not entities:
            return self._attach_treasure_forensics(records)

        by_id = {}
        for state in entities:
            eid = str(state.get('entity_id') or '')
            if eid:
                by_id[eid] = state
        if not by_id:
            return self._attach_treasure_forensics(records)

        seen = set()
        for rec in records:
            st = rec.get('structured') if isinstance(rec, dict) else None
            if not isinstance(st, dict):
                continue
            box = st.get('envelope') if isinstance(st.get('envelope'), dict) else (st.get('treasure_box') if isinstance(st.get('treasure_box'), dict) else None)
            if not isinstance(box, dict):
                continue
            eid = str(box.get('envelope_id') or '')
            state = by_id.get(eid)
            if not state:
                continue
            seen.add(eid)
            amount = state.get('amount_coins') if state.get('amount_known') else None
            if amount not in (None, '', 0, '0'):
                box['diamond_count'] = int(amount)
                box['treasure_pool_coins'] = int(amount)
                if box.get('total_spend_coins') in (None, '', 0, '0'):
                    box['total_spend_coins'] = int(amount)
                box['amount_source'] = 'v3_entity_reconciled'
                box['amount_candidates'] = [
                    {'amount': int(amount), 'amount_source': src}
                    for src in (state.get('amount_sources') or ['v3_entity'])
                ]
                box['complete'] = True
                box['source_gap'] = not bool(state.get('lifecycle_complete'))
                box.pop('incomplete_reason', None)
            if state.get('amount_conflict'):
                box['amount_conflict'] = True
                box['amount_observations'] = state.get('amount_observations') or {}
            legacy_total = state.get('legacy_portal_total_coins') if state.get('legacy_portal_total_known') else None
            if legacy_total not in (None, '', 0, '0'):
                box['legacy_portal_total_coins'] = int(legacy_total)
                box['legacy_portal_total_derived'] = True
                box['legacy_portal_semantics'] = state.get('legacy_portal_semantics') or 'v2.21-v3.10_compat'
                box['legacy_portal_confidence'] = 'compatibility_not_protocol_money_proof'
                box['legacy_portal_sources'] = list(state.get('legacy_portal_sources') or [])
                comps = state.get('legacy_portal_components') or {}
                if comps.get('pool') not in (None, '', 0, '0'):
                    box['legacy_portal_pool_component'] = int(comps.get('pool'))
                if comps.get('aux') not in (None, '', 0, '0'):
                    box['legacy_portal_aux_component'] = int(comps.get('aux'))
                if comps.get('aux_source'):
                    box['legacy_portal_aux_source'] = comps.get('aux_source')
            if state.get('legacy_portal_total_conflict'):
                box.pop('legacy_portal_total_coins', None)
                box['legacy_portal_conflict_values'] = sorted(int(x) for x in (state.get('legacy_portal_observations') or {}).keys())

        # If the entity exists but every append-only row was missed/rebuilt before the GUI
        # saw it, synthesize one presentation-only row so the operator still sees the box.
        for eid, state in by_id.items():
            if eid in seen:
                continue
            amount = state.get('amount_coins') if state.get('amount_known') else None
            records.append({
                'schema_version': '4.0', 'collector_version': APP_VERSION,
                'captured_at': state.get('last_seen_at') or state.get('first_seen_at') or '',
                'room_id': state.get('room_id') or '', 'kind': 'treasure_box', 'source': 'v3_entity',
                'structured': {
                    'type': 'treasure_box', 'message': '宝箱',
                    'treasure_box': {
                        'envelope_id': eid, 'room_id': state.get('room_id') or '',
                        'diamond_count': int(amount) if amount not in (None, '', 0, '0') else None,
                        'treasure_pool_coins': int(amount) if amount not in (None, '', 0, '0') else None,
                        'total_spend_coins': int(amount) if amount not in (None, '', 0, '0') else None,
                        'amount_source': 'v3_entity_reconciled' if amount not in (None, '', 0, '0') else None,
                        'amount_candidates': [
                            {'amount': int(amount), 'amount_source': src}
                            for src in (state.get('amount_sources') or ['v3_entity'])
                        ] if amount not in (None, '', 0, '0') else [],
                        'legacy_portal_total_coins': int(state.get('legacy_portal_total_coins')) if state.get('legacy_portal_total_known') and state.get('legacy_portal_total_coins') not in (None, '', 0, '0') else None,
                        'legacy_portal_total_derived': bool(state.get('legacy_portal_total_known')),
                        'legacy_portal_semantics': state.get('legacy_portal_semantics'),
                        'legacy_portal_confidence': 'compatibility_not_protocol_money_proof' if state.get('legacy_portal_total_known') else None,
                        'legacy_portal_sources': list(state.get('legacy_portal_sources') or []),
                        'lifecycle': 'entity', 'complete': bool(state.get('amount_known')),
                        'source_gap': bool(state.get('source_gap')),
                    },
                },
            })
        return self._attach_treasure_forensics(records)

    def tiktok_system_data(self):
        self.update_gui_cache()
        with self.lock:
            return list(self.tt_system_records)

    def dashboard_summary(self):
        with self.lock:
            now = time.time()
            while self.event_times and self.event_times[0] < now - 3600:
                self.event_times.popleft()
            per_min = sum(1 for x in self.event_times if x >= now - 60)
            return {
                "comment_events": int(self.counts.get("comment", 0)) + int(self.counts.get("emote_chat", 0)),
                "comment_users": len(self.summary_comment_users),
                "gift_value": self.summary_gift_value,
                "gift_users": len(self.summary_gift_users),
                "likes": self.summary_like_total,
                "share": int(self.counts.get("share", 0)),
                "follow": int(self.counts.get("follow", 0)),
                "treasure_boxes": len(self.summary_treasure_ids) + int(self.summary_treasure_noid),
                "treasure_events": int(self.counts.get("treasure_box", 0)),
                "events_per_min": per_min,
            }

    def _events_for_range(self, minutes, reference_ts=None):
        anchor = float(reference_ts) if reference_ts is not None else time.time()
        cutoff = anchor - minutes * 60 if minutes is not None else None
        with self.lock:
            revision = self.analytics_revision
            if cutoff is None:
                return list(self.analytics_events), revision
            if self.analytics_timestamps_sorted:
                start = bisect_left(self.analytics_timestamps, cutoff)
                return self.analytics_events[start:], revision
            events = list(self.analytics_events)
        return [e for e in events if e.get("ts", 0) >= cutoff], revision

    @staticmethod
    def _profile(e):
        return {
            "key": e.get("user_key") or "",
            "user": e.get("user") or "—",
            "level": e.get("level"),
            "unique_id": e.get("unique_id") or "",
            "display_id": e.get("display_id") or "",
            "avatar_url": e.get("avatar_url") or "",
        }

    def analytics(self, range_name, reference_ts=None):
        minutes = {"10": 10, "30": 30, "all": None}.get(str(range_name), None)
        anchor = float(reference_ts) if reference_ts is not None else time.time()
        cache_key = str(range_name or "all") + (f"@{reference_ts}" if reference_ts is not None else "")
        with self.lock:
            cached = self.analytics_cache.get(cache_key)
            rev = self.analytics_revision
            if cached and cached[0] == rev and (minutes is None or cached[2] <= anchor <= cached[3]):
                return cached[1]
        events, revision = self._events_for_range(minutes, anchor)
        expires_at = min((e["ts"] + minutes * 60 for e in events), default=float("inf")) if minutes is not None else float("inf")
        comment_users = {}
        like_users = {}
        gift_users = {}
        gifts = {}
        summary = {"comments": 0, "comment_users": 0, "gift_value": 0, "gift_users": 0, "likes": 0, "shares": 0, "follows": 0}

        for e in events:
            k = e.get("kind")
            uk = e.get("user_key") or ""
            if k in ("comment", "emote_chat"):
                summary["comments"] += 1
                if uk:
                    row = comment_users.setdefault(uk, {**self._profile(e), "count": 0})
                    row["count"] += 1
            elif k == "like":
                cnt = int(e.get("like_count") or 0)
                summary["likes"] += cnt
                if uk:
                    row = like_users.setdefault(uk, {**self._profile(e), "count": 0})
                    row["count"] += cnt
            elif k == "gift":
                val = int(e.get("value") or 0)
                qty = int(e.get("qty") or 0)
                summary["gift_value"] += val
                if uk:
                    urow = gift_users.setdefault(uk, {**self._profile(e), "qty": 0, "value": 0, "gifts": {}})
                    urow["qty"] += qty
                    urow["value"] += val
                    gkey = e.get("gift_key") or e.get("gift_en") or "Gift"
                    g = urow["gifts"].setdefault(gkey, {
                        "key": gkey, "gift_id": e.get("gift_id") or "", "en": e.get("gift_en") or "Gift",
                        "ja": e.get("gift_ja") or "", "image": e.get("gift_image") or "", "qty": 0, "value": 0, "unit": e.get("unit") or 0
                    })
                    g["qty"] += qty
                    g["value"] += val
                gkey = e.get("gift_key") or e.get("gift_en") or "Gift"
                grow = gifts.setdefault(gkey, {
                    "key": gkey, "gift_id": e.get("gift_id") or "", "en": e.get("gift_en") or "Gift",
                    "ja": e.get("gift_ja") or "", "image": e.get("gift_image") or "", "qty": 0, "value": 0,
                    "unit": e.get("unit") or 0, "users": {}
                })
                grow["qty"] += qty
                grow["value"] += val
                if uk:
                    ur = grow["users"].setdefault(uk, {**self._profile(e), "qty": 0, "value": 0, "events": []})
                    ur["qty"] += qty
                    ur["value"] += val
                    ur["events"].append({
                        "time": e.get("time") or "", "qty": qty, "unit": int(e.get("unit") or 0),
                        "value": val, "msg_id": e.get("msg_id") or ""
                    })
            elif k == "share":
                summary["shares"] += 1
            elif k == "follow":
                summary["follows"] += 1

        summary["comment_users"] = len(comment_users)
        summary["gift_users"] = len(gift_users)
        cu = sorted(comment_users.values(), key=lambda x: (-x["count"], x["user"]))
        lu = sorted(like_users.values(), key=lambda x: (-x["count"], x["user"]))
        gu = []
        for row in gift_users.values():
            row = dict(row)
            row["gifts"] = sorted(row["gifts"].values(), key=lambda x: (-x["value"], -x["qty"], x["en"]))
            gu.append(row)
        gu.sort(key=lambda x: (-x["value"], -x["qty"], x["user"]))
        gg = []
        for row in gifts.values():
            row = dict(row)
            users = []
            for ur in row["users"].values():
                ur = dict(ur)
                ur["events"] = sorted(ur.get("events") or [], key=lambda x: x.get("time") or "", reverse=True)
                users.append(ur)
            row["users"] = sorted(users, key=lambda x: (-x["value"], -x["qty"], x["user"]))
            gg.append(row)
        gg.sort(key=lambda x: (-x["value"], -x["qty"], x["en"]))
        result = {"range": cache_key, "revision": revision, "summary": summary, "comment_users": cu, "like_users": lu, "gift_users": gu, "gifts": gg}
        with self.lock:
            if self.analytics_revision == revision:
                self.analytics_cache[cache_key] = (revision, result, anchor, expires_at)
        return result

    def start_timed_gifts(self, duration_sec=0):
        """Start a gift-only time window over the existing analytics stream."""
        try:
            duration_sec = max(0, int(duration_sec or 0))
        except Exception:
            duration_sec = 0
        now = time.time()
        with self.lock:
            self.timed_gift_started_at = now
            self.timed_gift_stopped_at = None
            self.timed_gift_auto_stop_at = (now + duration_sec) if duration_sec > 0 else None
            self.timed_gift_generation += 1
        return self.timed_gift_view()

    def stop_timed_gifts(self):
        now = time.time()
        with self.lock:
            if self.timed_gift_started_at is not None and self.timed_gift_stopped_at is None:
                end = now
                if self.timed_gift_auto_stop_at is not None:
                    end = min(end, self.timed_gift_auto_stop_at)
                self.timed_gift_stopped_at = end
                self.timed_gift_generation += 1
        return self.timed_gift_view()

    def timed_gift_view(self):
        """Aggregate gifts inside the selected stopwatch window without duplicating storage."""
        now = time.time()
        with self.lock:
            start = self.timed_gift_started_at
            stopped = self.timed_gift_stopped_at
            auto = self.timed_gift_auto_stop_at
            if start is not None and stopped is None and auto is not None and now >= auto:
                stopped = auto
                self.timed_gift_stopped_at = auto
                self.timed_gift_generation += 1
            generation = self.timed_gift_generation
            events = list(self.analytics_events)
        active = start is not None and stopped is None
        if start is None:
            return {"active": False, "started": False, "generation": generation, "start_ts": None, "end_ts": None,
                    "auto_stop_ts": None, "elapsed_sec": 0, "remaining_sec": None,
                    "summary": {"gift_value": 0, "gift_qty": 0, "gift_events": 0, "gift_users": 0, "gift_types": 0},
                    "events": [], "gift_users": [], "gifts": []}
        end = stopped if stopped is not None else min(now, auto) if auto is not None else now
        selected = [e for e in events if e.get("kind") == "gift" and float(e.get("ts") or 0) >= start and float(e.get("ts") or 0) <= end]
        users = {}
        gifts = {}
        event_rows = []
        total_value = total_qty = 0
        for e in selected:
            qty = int(e.get("qty") or 0)
            val = int(e.get("value") or 0)
            total_qty += qty
            total_value += val
            profile = self._profile(e)
            uk = e.get("user_key") or ""
            gkey = e.get("gift_key") or e.get("gift_en") or "Gift"
            base_gift = {"key": gkey, "gift_id": e.get("gift_id") or "", "en": e.get("gift_en") or "Gift",
                         "ja": e.get("gift_ja") or "", "image": e.get("gift_image") or "", "unit": int(e.get("unit") or 0)}
            event_rows.append({**profile, **base_gift, "time": e.get("time") or "", "ts": e.get("ts") or 0,
                               "qty": qty, "value": val, "msg_id": e.get("msg_id") or ""})
            if uk:
                u = users.setdefault(uk, {**profile, "qty": 0, "value": 0, "events": 0, "gifts": {}})
                u["qty"] += qty; u["value"] += val; u["events"] += 1
                ug = u["gifts"].setdefault(gkey, {**base_gift, "qty": 0, "value": 0})
                ug["qty"] += qty; ug["value"] += val
            g = gifts.setdefault(gkey, {**base_gift, "qty": 0, "value": 0, "events": 0, "users": {}})
            g["qty"] += qty; g["value"] += val; g["events"] += 1
            if uk:
                gu = g["users"].setdefault(uk, {**profile, "qty": 0, "value": 0})
                gu["qty"] += qty; gu["value"] += val
        event_rows.sort(key=lambda x: float(x.get("ts") or 0), reverse=True)
        user_rows=[]
        for row in users.values():
            x=dict(row); x["gifts"]=sorted(x["gifts"].values(), key=lambda z:(-z["value"],-z["qty"],z["en"])); user_rows.append(x)
        user_rows.sort(key=lambda x:(-x["value"],-x["qty"],x["user"]))
        gift_rows=[]
        for row in gifts.values():
            x=dict(row); x["users"]=sorted(x["users"].values(), key=lambda z:(-z["value"],-z["qty"],z["user"])); gift_rows.append(x)
        gift_rows.sort(key=lambda x:(-x["value"],-x["qty"],x["en"]))
        remaining = max(0, auto-now) if active and auto is not None else None
        return {"active": active, "started": True, "generation": generation, "start_ts": start, "end_ts": stopped,
                "auto_stop_ts": auto, "elapsed_sec": max(0, end-start), "remaining_sec": remaining,
                "summary": {"gift_value": total_value, "gift_qty": total_qty, "gift_events": len(event_rows),
                            "gift_users": len(users), "gift_types": len(gifts)},
                "events": event_rows, "gift_users": user_rows, "gifts": gift_rows}

    def user_comments(self, user_key, range_name, reference_ts=None):
        minutes = {"10": 10, "30": 30, "all": None}.get(str(range_name), None)
        events, _ = self._events_for_range(minutes, reference_ts)
        out = []
        for e in events:
            if e.get("kind") in ("comment", "emote_chat") and e.get("user_key") == user_key:
                out.append({
                    "time": e.get("time") or "", "message": e.get("message") or "", "emotes": e.get("emotes") or [],
                    "content_kind": e.get("content_kind") or "", "unrecognized_emote": bool(e.get("unrecognized_emote"))
                })
        out.sort(key=lambda x: x.get("time") or "", reverse=True)
        return out

    def user_summary(self, user_key):
        events, _ = self._events_for_range(None)
        selected = [e for e in events if e.get("user_key") == user_key]
        if not selected:
            return None
        profile = self._profile(selected[-1])
        stats = {"comments": 0, "likes": 0, "gift_qty": 0, "gift_value": 0, "gift_types": set(), "joins": 0, "shares": 0, "follows": 0, "treasure_boxes": 0}
        for e in selected:
            k = e.get("kind")
            if k in ("comment", "emote_chat"): stats["comments"] += 1
            elif k == "like": stats["likes"] += int(e.get("like_count") or 0)
            elif k == "gift":
                stats["gift_qty"] += int(e.get("qty") or 0)
                stats["gift_value"] += int(e.get("value") or 0)
                stats["gift_types"].add(e.get("gift_key") or e.get("gift_en") or "Gift")
            elif k == "join": stats["joins"] += 1
            elif k == "share": stats["shares"] += 1
            elif k == "follow": stats["follows"] += 1
            elif k == "treasure_box": stats["treasure_boxes"] += 1
        stats["gift_types"] = len(stats["gift_types"])
        return {**profile, **stats, "first": selected[0].get("time") or "", "last": selected[-1].get("time") or ""}

    @staticmethod
    def count_lines(path):
        if not path.exists():
            return 0
        try:
            with path.open("rb") as f:
                return sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1024 * 1024), b""))
        except Exception:
            return 0

    def integrity(self):
        now = time.time()
        with self.lock:
            if self._integrity_cache_value is not None and now - self._integrity_cache_at < 2.0:
                return self._integrity_cache_value
            sd = self.session_dir
            hidden, collector_counts = {}, {}
            if self.collector is not None:
                try: hidden = dict(self.collector.counts_clean)
                except Exception: pass
                try: collector_counts = dict(self.collector.counts_raw)
                except Exception: pass
        if not sd:
            value = {"events_all_lines": 0, "events_raw_lines": 0, "events_clean_lines": 0, "hidden": {}, "collector_raw_counts": {}, "note": "等待采集"}
        else:
            all_count = 0
            raw_count = 0
            clean_count = self.count_lines(Path(sd) / "events_clean.jsonl")
            if self.collector is not None:
                try: all_count = int(self.collector.counts_all.get("received", 0))
                except Exception: pass
                try: raw_count = int(self.collector.storage_errors.get("raw_saved", 0))
                except Exception: pass
                if not clean_count:
                    try:
                        clean_count = sum(int(v) for k, v in self.collector.counts_clean.items() if k in {"connect","disconnect","comment","emote_chat","gift","envelope","treasure_box","join","like","share","follow"})
                    except Exception: pass
            value = {
                "events_all_lines": all_count,
                "events_raw_lines": raw_count,
                "events_clean_lines": clean_count,
                "hidden": hidden,
                "collector_raw_counts": collector_counts,
                "note": "All=完整性计数；Raw=选择性压缩诊断样本；Clean=完整业务事件。",
            }
        with self.lock:
            self._integrity_cache_at = now
            self._integrity_cache_value = value
        return value

    def process_stats(self):
        with self.lock:
            sd = Path(self.session_dir) if self.session_dir else None
            state = self.status
            err = self.error
            reconnect = {}
            if self.collector is not None:
                try:
                    reconnect = self.collector.connection_snapshot()
                    if state not in {"stopping", "stopping_wait_next", "waiting_next", "starting_next", "ended", "stopped", "error"}:
                        state = reconnect.get("state") or state
                except Exception:
                    pass
            last_event = self.last_event_at
            clean_offset = self.clean_offset
            clean_path = self.clean_path
            storage_errors = {}
            if self.collector is not None:
                try: storage_errors = dict(self.collector.storage_errors)
                except Exception: pass
        files = {}
        for name in ("events_canonical.jsonl", "events_canonical.jsonl.gz", "session.db", "v3_status.json", "v3_summary.json", "session_v3.xlsx", "canonical/events.csv", "canonical/summary.csv", "events_clean.jsonl", "events_clean.jsonl.gz", "events_raw.jsonl.gz", "schema.json", "session_ai.json", "session.xlsx", "csv/events.csv", "csv/users.csv", "csv/gifts.csv", "csv/summary.csv"):
            p = sd / name if sd else None
            try: files[name] = p.stat().st_size if p and p.exists() else 0
            except Exception: files[name] = 0
        lag = 0
        try:
            lag = max(0, clean_path.stat().st_size - clean_offset) if clean_path and clean_path.exists() else 0
        except Exception:
            pass
        data = {
            "available": PROC is not None,
            "pid": os.getpid(), "version": APP_VERSION, "instance_id": INSTANCE_ID, "port": BOUND_PORT,
            "uptime_sec": int(time.time() - PROCESS_STARTED), "status": state, "last_event": last_event,
            "event_rate": self.dashboard_summary().get("events_per_min", 0), "cache_lag_bytes": lag,
            "files": files, "files_human": {k: _human_bytes(v) for k, v in files.items()}, "session_dir": str(sd or ""),
            "storage_errors": storage_errors, "reconnect": reconnect,
            "next_live": {
                "waiting": self.status == "waiting_next",
                "previous_room_ids": sorted(self.wait_previous_rooms),
                "last_check_at": self.wait_last_check_at,
                "last_reason": self.wait_last_reason,
                "last_room_id": self.wait_last_room_id,
            },
        }
        if PROC is not None:
            try:
                mem = PROC.memory_info()
                io = PROC.io_counters() if hasattr(PROC, "io_counters") else None
                data.update({
                    "cpu_percent": round(PROC.cpu_percent(None), 1),
                    "memory_mb": round(mem.rss / 1024 / 1024, 1),
                    "memory_percent": round(PROC.memory_percent(), 2),
                    "system_memory_percent": round(psutil.virtual_memory().percent, 1),
                    "threads": PROC.num_threads(),
                    "read_bytes": int(getattr(io, "read_bytes", 0) or 0),
                    "write_bytes": int(getattr(io, "write_bytes", 0) or 0),
                    "read_human": _human_bytes(getattr(io, "read_bytes", 0) or 0),
                    "write_human": _human_bytes(getattr(io, "write_bytes", 0) or 0),
                })
            except Exception:
                data["available"] = False
        level, message = "normal", ""
        # storage_errors contains normal *_saved counters too. Only actual
        # write failures should mark the instance unhealthy.
        storage_failures = {
            k: v for k, v in storage_errors.items()
            if k.endswith("_write_failed") and int(v or 0) > 0
        }
        if state == "error" or err or storage_failures:
            level, message = "bad", "采集或文件写入出现异常"
        elif data.get("cpu_percent", 0) >= 85 or data.get("memory_mb", 0) >= 1536 or lag >= 5 * 1024 * 1024:
            level, message = "warn", "当前实例负载较高或 GUI 读取出现积压"
        data["health"] = {"level": level, "message": message}
        return data



def gift_catalog_view():
    refresh_gift_name_map_if_needed()
    CTRL.update_gui_cache()
    with CTRL.lock:
        c = CTRL.collector
        observed_profiles = dict(CTRL.gift_profiles)
    tiktok = {}
    try:
        if c is not None:
            # Read the in-memory catalog only. Viewing the catalog must not rebuild it or
            # write collector log entries on every HTTP poll.
            tiktok = dict(c.gift_catalog_by_id or {})
            GIFT_SYNC.set_tiktok_hints(tiktok)
    except Exception:
        pass
    synced_rows = {str(x.get("gift_id") or ""): x for x in GIFT_SYNC.rows() if x.get("gift_id")}
    tiktok_saved = GIFT_SYNC.tiktok_rows()
    gids = set(tiktok) | set(tiktok_saved) | set(synced_rows) | set(GIFT_NAMES.get("by_gift_id") or {}) | set(observed_profiles)
    rows = []
    for gid in gids:
        te = tiktok.get(gid) or {}
        sr = synced_rows.get(gid) or {}
        th = tiktok_saved.get(gid) or {}
        op = observed_profiles.get(gid) or {}
        en = str(te.get("catalog_name") or th.get("en") or op.get("en") or op.get("n") or "")
        ja_map = (GIFT_NAMES.get("by_gift_id") or {})
        ja = ja_map.get(gid) or te.get("name_ja") or op.get("ja") or (th.get("en") if any("\u3040" <= c <= "\u30ff" for c in str(th.get("en") or "")) else "") or ""
        value = next((v for v in (te.get("diamond_count"), th.get("coins"), op.get("v"), sr.get("coins")) if v not in (None, "")), None)
        try:
            unit = int(value) if value is not None else None
        except (ValueError, TypeError):
            unit = None
        image = te.get("image_url") or th.get("image") or op.get("img") or ""
        display_source=(GIFT_NAMES.get("source_by_gift_id") or {}).get(gid)
        if not display_source:
            if ja and te.get("name_ja")==ja: display_source="tiktok-ja"
            elif ja and op.get("ja")==ja: display_source="observed"
            else: display_source="tiktok" if (te or th) else "fallback"
        rows.append({
            "gift_id": gid, "en": en, "ja": ja, "unit": unit, "unit_known": unit is not None, "image": image,
            "synced": display_source in {"synced","synced-region","synced-detail","synced-community","synced-locale","seed"}, "source": display_source,
            "verified": bool(sr.get("verified")) if sr and display_source in {"synced","synced-region","synced-detail","synced-community","synced-locale","seed"} else False,
            "resolved_by": sr.get("resolved_by") if sr else "",
            "observed": bool(op),
        })
    rows.sort(key=lambda x: (-int(x.get("unit") or 0), x.get("ja") or x.get("en") or x.get("gift_id")))
    return {"status": GIFT_SYNC.status(), "rows": rows, "count": len(rows)}

CTRL = CollectorController()
GIFT_SYNC = GiftCatalogSync(BASE)
def _history_live_active():
    # A full UI snapshot reports worker state and can run database/UI work.
    # Background queries only need to know whether capture owns the resources.
    capture_thread = CTRL.thread
    return CTRL.status in {
        'starting', 'starting_next', 'running', 'reconnecting', 'stopping', 'stopping_wait_next',
    } or bool(capture_thread and capture_thread.is_alive())


history_database._session_path = lambda: CTRL.session_dir if _history_live_active() else None
history_database.init(live_active=_history_live_active, default_archive=DATA_ROOT)
# Prevent automatic history rescans from repeatedly interrupting long offline
# audience snapshot generation. Manual scans still take priority and cause a pause.
history_database.set_auto_scan_guard(audience_analytics.snapshot_in_progress)


def storage_view():
    snap = core.storage_settings_snapshot()
    snap["active_session"] = bool(CTRL.thread and CTRL.thread.is_alive())
    return snap

def apply_data_root(path_text=None, use_default=False):
    global DATA_ROOT
    if CTRL.thread and CTRL.thread.is_alive():
        raise RuntimeError("cannot change data root while collecting")
    snap = core.set_data_root(path_text, use_default=use_default)
    DATA_ROOT = core.DATA
    return snap

def auth_view():
    snap = auth_session.status()
    snap["active_session"] = bool(CTRL.thread and CTRL.thread.is_alive())
    snap["qr"] = auth_session.qr_status()
    return snap

def apply_auth(body):
    if CTRL.thread and CTRL.thread.is_alive():
        raise RuntimeError("cannot change TikTok authentication while collecting")
    if not bool(body.get("enabled")):
        return auth_session.disable()
    return auth_session.save(
        body.get("sessionid", ""),
        body.get("tt_target_idc", ""),
        bool(body.get("acknowledged")),
    )

def _history_path(session_id):
    raw = str(session_id or "").strip().replace("\\", "/").strip("/")
    if not raw:
        raise ValueError("missing history session")
    root = DATA_ROOT.resolve()
    path = (root / raw).resolve()
    try:
        common = Path(os.path.commonpath([str(root), str(path)]))
    except Exception:
        raise ValueError("invalid history session")
    if common != root or not path.is_dir():
        raise ValueError("invalid history session")
    if not (path / "events_clean.jsonl.gz").exists() or not (path / "session_ai.json").exists():
        raise ValueError("history session is incomplete or still collecting")
    return path


def list_history_sessions():
    rows = []
    if not DATA_ROOT.exists():
        return rows
    for meta_path in DATA_ROOT.rglob("session_ai.json"):
        sd = meta_path.parent
        if not (sd / "events_clean.jsonl.gz").exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            sess = meta.get("session") if isinstance(meta, dict) else {}
            if not isinstance(sess, dict): sess = {}
            clean = sess.get("clean_counts") if isinstance(sess.get("clean_counts"), dict) else {}
            if not clean and (sd / "event_counts.json").exists():
                ec = json.loads((sd / "event_counts.json").read_text(encoding="utf-8-sig"))
                clean = ec.get("clean") if isinstance(ec, dict) and isinstance(ec.get("clean"), dict) else {}
            started = str(sess.get("started_at") or "")
            ended = str(sess.get("ended_at") or "")
            duration = None
            try:
                duration = max(0, int(datetime.fromisoformat(ended).timestamp() - datetime.fromisoformat(started).timestamp()))
            except Exception:
                pass
            rows.append({
                "id": sd.relative_to(DATA_ROOT).as_posix(),
                "target": str(sess.get("target") or ""),
                "room_id": str(sess.get("room_id") or ""),
                "primary_room_id": str(sess.get("primary_room_id") or sess.get("room_id") or ""),
                "room_ids": [str(x) for x in (sess.get("room_ids") or ([sess.get("room_id")] if sess.get("room_id") else [])) if x],
                "started_at": started,
                "ended_at": ended,
                "duration_sec": duration,
                "version": str(((meta.get("collector") or {}).get("version")) if isinstance(meta, dict) else ""),
                "counts": clean,
            })
        except Exception:
            continue
    rows.sort(key=lambda x: x.get("started_at") or "", reverse=True)
    return rows


def load_history_controller(session_id):
    # Fresh read on every request. No process-level history cache by design.
    sd = _history_path(session_id)
    meta = json.loads((sd / "session_ai.json").read_text(encoding="utf-8-sig"))
    sess = meta.get("session") if isinstance(meta, dict) else {}
    if not isinstance(sess, dict): sess = {}
    ctrl = CollectorController()
    ctrl.target = str(sess.get("target") or "")
    ctrl.status = "stopped"
    ctrl.session_dir = sd
    records = []
    invalid = 0
    with gzip.open(sd / "events_clean.jsonl.gz", "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                invalid += 1
                continue
            records.append(rec)
            ctrl.counts[ctrl._kind(rec)] += 1
            ctrl._ingest_analytics(rec)
    ctrl.invalid_clean_lines = invalid
    reference_ts = max((e.get("ts", 0) for e in ctrl.analytics_events), default=time.time())
    return sd, meta, sess, ctrl, records, reference_ts


def history_state_bundle(session_id, range_name="all"):
    sd, meta, sess, ctrl, records, reference_ts = load_history_controller(session_id)
    counts = dict(ctrl.counts)
    raw_lines = 0
    raw_path = sd / "events_raw.jsonl.gz"
    if raw_path.exists():
        try:
            with gzip.open(raw_path, "rt", encoding="utf-8", errors="replace") as f:
                raw_lines = sum(1 for _ in f)
        except Exception:
            raw_lines = 0
    state = {
        "status": "stopped", "target": ctrl.target, "error": "", "session_dir": str(sd), "alive": False,
        "reconnect": {}, "history": True, "started_at": sess.get("started_at"), "ended_at": sess.get("ended_at"),
    }
    summary = ctrl.dashboard_summary()
    summary["events_per_min"] = 0
    moderation_counts = MODERATION_ENGINE.annotate_records(records)
    bundle = {
        "history": True, "history_id": str(session_id), "state": state, "instance_id": INSTANCE_ID,
        "gui_port": BOUND_PORT, "records": records, "counts": counts, "truncated": False,
        "recent_limit": len(records), "invalid_clean_lines": ctrl.invalid_clean_lines,
        "integrity": {"events_all_lines": 0, "events_raw_lines": raw_lines, "events_clean_lines": len(records),
                      "hidden": {}, "collector_raw_counts": {}, "note": "历史只读；每次打开都重新读取归档文件。"},
        "summary": summary,
        "process": {"available": False, "status": "history", "version": str(((meta.get("collector") or {}).get("version")) if isinstance(meta, dict) else APP_VERSION),
                    "instance_id": INSTANCE_ID, "port": BOUND_PORT, "session_dir": str(sd), "files_human": {}},
        "analytics": ctrl.analytics(range_name, reference_ts),
        "moderation": MODERATION_ENGINE.status(), "moderation_counts": moderation_counts,
        "moderation_revision": MODERATION_ENGINE.revision,
    }
    return bundle, ctrl, reference_ts


def history_html():
    return r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TikTok LIVE Collector · 历史记录</title>
<style>
:root{color-scheme:dark;--bg:#0d1014;--panel:#191e25;--line:#303844;--text:#eef2f7;--muted:#96a1b0;--accent:#83a9ff}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:Segoe UI,Arial,"Microsoft YaHei",sans-serif}.wrap{max-width:1180px;margin:0 auto;padding:26px}.head{display:flex;gap:12px;align-items:center;justify-content:space-between;margin-bottom:16px}.head h1{margin:0;font-size:23px}.sub{color:var(--muted);font-size:12px;margin-top:5px}.tools{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0}.tools input,.tools select,.tools button{background:#11161c;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:9px 11px;font:inherit}.tools input{min-width:300px;flex:1}.tools button{cursor:pointer}.box{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:10px 12px;border-bottom:1px solid #272e38;text-align:left;white-space:nowrap}th{color:#bdc7d6;background:#222933;position:sticky;top:0}tbody tr{cursor:pointer}tbody tr:hover{background:#232a33}.target{font-weight:700}.muted{color:var(--muted)}.empty{padding:40px;text-align:center;color:var(--muted)}
</style></head><body><div class="wrap"><div class="head"><div><h1>历史记录</h1><div class="sub">只显示已经完成并压缩保存的 session；读取历史数据不会进入正在采集的 WebSocket 链路。</div></div><button onclick="window.open('/', '_blank')" style="background:#202630;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:9px 11px;cursor:pointer">打开实时页面</button></div>
<div class="tools"><input id="q" placeholder="筛选：日期 / 直播间 / room id / 版本"><select id="target"><option value="">全部直播间</option></select><button id="reload">刷新列表</button><button id="allHistory">读取该直播间全部历史</button><span id="allHint" class="muted"></span></div>
<div class="box"><table><thead><tr><th>开始时间</th><th>直播间</th><th>时长</th><th>评论</th><th>礼物</th><th>宝箱事件</th><th>入场</th><th>版本</th></tr></thead><tbody id="rows"></tbody></table><div id="empty" class="empty" style="display:none">没有已完成的历史 session</div></div></div>
<script>let all=[];const esc=x=>String(x??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));function dt(s){if(!s)return'—';const d=new Date(s);return Number.isFinite(d.getTime())?new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(d):String(s).replace('T',' ').slice(0,19)}function dur(n){n=Number(n);if(!Number.isFinite(n))return'—';const h=Math.floor(n/3600),m=Math.floor(n%3600/60),s=Math.floor(n%60);return(h?h+'h ':'')+m+'m '+s+'s'}function render(){const q=document.getElementById('q').value.trim().toLowerCase(),t=document.getElementById('target').value;const rows=all.filter(x=>(!t||x.target===t)&&(!q||[x.id,x.target,x.room_id,x.primary_room_id,(x.room_ids||[]).join(' '),x.version,x.started_at].join(' ').toLowerCase().includes(q)));document.getElementById('rows').innerHTML=rows.map(x=>`<tr data-id="${esc(x.id)}"><td>${esc(dt(x.started_at))}</td><td class="target">${esc(x.target||'—')}</td><td>${esc(dur(x.duration_sec))}</td><td>${esc(Number((x.counts||{}).comment||0)+Number((x.counts||{}).emote_chat||0))}</td><td>${esc((x.counts||{}).gift||0)}</td><td>${esc(Number((x.counts||{}).treasure_box||0)+Number((x.counts||{}).envelope||0))}</td><td>${esc((x.counts||{}).join||0)}</td><td>${esc(x.version||'—')}</td></tr>`).join('');document.getElementById('empty').style.display=rows.length?'none':'block';document.querySelectorAll('tr[data-id]').forEach(tr=>tr.onclick=()=>{location.href='/?history='+encodeURIComponent(tr.dataset.id)})}async function load(){document.getElementById('rows').innerHTML='<tr><td colspan="8" class="muted">正在读取历史目录…</td></tr>';const r=await fetch('/api/history',{cache:'no-store'}),j=await r.json();all=j.sessions||[];const sel=document.getElementById('target'),cur=sel.value,targets=[...new Set(all.map(x=>x.target).filter(Boolean))].sort();sel.innerHTML='<option value="">全部直播间</option>'+targets.map(x=>`<option>${esc(x)}</option>`).join('');sel.value=targets.includes(cur)?cur:'';render()}document.getElementById('allHistory').onclick=()=>{const selected=document.getElementById('target').value;const targets=[...new Set(all.map(x=>x.target).filter(Boolean))];const target=selected||(targets.length===1?targets[0]:'');if(!target){document.getElementById('allHint').textContent='请先选择一个直播间';return;}location.href='/history/all?target='+encodeURIComponent(target);};document.getElementById('q').oninput=render;document.getElementById('target').onchange=render;document.getElementById('reload').onclick=load;load().catch(e=>{document.getElementById('rows').innerHTML=`<tr><td colspan="8">${esc(e.message)}</td></tr>`})</script></body></html>"""


HTML = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TikTok LIVE Collector v__VERSION__ · __INSTANCE__</title>
<style>
:root{color-scheme:dark;--bg:#0d1014;--side:#14181e;--panel:#191e25;--panel2:#202630;--line:#303844;--line2:#272e38;--text:#eef2f7;--muted:#96a1b0;--good:#77d49a;--warn:#f0c46e;--bad:#ff7f86;--accent:#83a9ff;--comment:#8cb4ff;--gift:#f3bd69;--join:#7cd6ad;--like:#ff93aa;--share:#c9a3ff;--follow:#75d0e6;--emote:#e4a0ef;--unknown:#a8afb9}
*{box-sizing:border-box}html,body{height:100%;margin:0}body{background:var(--bg);color:var(--text);font-family:Segoe UI,Arial,"Microsoft YaHei","Yu Gothic UI",sans-serif;overflow:hidden}button,input,select{font:inherit}button:disabled{opacity:.42;cursor:not-allowed!important}.hidden{display:none!important}
.app{display:grid;grid-template-columns:230px minmax(0,1fr);height:100vh}.sidebar{background:var(--side);border-right:1px solid var(--line);display:flex;flex-direction:column;min-width:0}.brand{padding:16px 15px 8px;font-weight:700;font-size:16px;line-height:1.4}.brand .ver{font-size:11px;font-weight:500;color:var(--muted)}
.livebox{margin:0 11px 10px;padding:10px;border:1px solid var(--line);border-radius:9px;background:#101419;font-size:12px;color:var(--muted);cursor:pointer}.livebox:hover{border-color:#536174;background:#141a21}.livebox .line{display:flex;gap:7px;align-items:center}.livebox .target{color:var(--text);font-weight:600;margin-top:6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.livebox .instance{font-size:10px;margin-top:6px;color:#778292;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.sourcebox{margin-top:8px;padding-top:7px;border-top:1px solid #29313b;display:grid;gap:5px}.sourcerow{display:grid;grid-template-columns:12px minmax(0,1fr) auto;gap:6px;align-items:center;font-size:10.5px;line-height:1.3}.sourcerow .srcname{color:#c6d0dc;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.sourcerow .srcstate{font-weight:600;white-space:nowrap}.sourcedot{font-size:12px;line-height:1}.sourcecard{border:1px solid var(--line);background:#11151a;border-radius:9px;padding:10px}.sourcecard .head{display:flex;align-items:center;gap:7px;font-weight:700;margin-bottom:6px}.sourcecard .meta{font-size:11px;color:var(--muted);line-height:1.6;word-break:break-word}
.nav{padding:3px 7px;overflow:auto}.nav button{width:100%;display:flex;align-items:center;justify-content:space-between;border:0;background:transparent;color:var(--muted);padding:8px 10px;margin:2px 0;border-radius:7px;text-align:left;cursor:pointer;font-size:13px}.nav button:hover{background:var(--panel2);color:var(--text)}.nav button.active{background:#293447;color:#fff}.badge{min-width:30px;text-align:right;font-variant-numeric:tabular-nums;color:#bdc7d6}.sidebar-bottom{margin-top:auto;border-top:1px solid var(--line);padding:10px 12px;color:var(--muted);font-size:10.5px;line-height:1.55}
.main{min-width:0;display:flex;flex-direction:column;height:100vh}.topbar{display:flex;gap:7px;align-items:center;padding:10px 14px;border-bottom:1px solid var(--line);background:#11151a}.topbar input{flex:1;min-width:180px;background:#0c0f13;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:9px 11px;outline:none}.topbar button,.tabletools button,.seg button{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:7px;padding:8px 10px;cursor:pointer;white-space:nowrap}.topbar .start{background:#285aa8}.topbar .stop{background:#713a40}.langswitch{display:flex;gap:2px;margin-left:2px}.langswitch button{padding:7px 7px;font-size:11px}.langswitch button.active{border-color:#7397d0;background:#2b4770}.healthbar{padding:11px 14px;border-bottom:2px solid #9a7734;background:#4a3a1d;color:#ffe09a;font-size:13px;font-weight:700;line-height:1.45;cursor:pointer;box-shadow:inset 0 -1px 0 rgba(255,255,255,.04)}.healthbar:before{content:"⚠ ";font-size:15px}.healthbar.bad{border-color:#a84c55;background:#57272d;color:#ffc0c5}.healthbar.bad:before{content:"⛔ "}.healthbar .healthmeta{font-weight:500;opacity:.9;margin-left:8px}
.content{display:flex;flex-direction:column;min-height:0;flex:1;padding:12px 14px 14px}.pagehead{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:9px}.pagehead h1{font-size:20px;margin:0}.pagehead .sub{font-size:12px;color:var(--muted);margin-top:3px}.follow-state{font-size:12px;color:var(--muted);white-space:nowrap}.follow-state.paused{color:var(--warn)}
.summary{display:grid;grid-template-columns:repeat(4,minmax(115px,1fr));gap:8px;margin-bottom:10px}.card{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:10px}.card .k{font-size:11px;color:var(--muted)}.card .v{font-size:22px;font-weight:700;margin-top:3px;font-variant-numeric:tabular-nums}.integrity-list{margin-top:10px;background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:12px;font-size:13px;line-height:1.75;word-break:break-word}.integrity-grid{display:grid;grid-template-columns:repeat(3,minmax(150px,1fr));gap:9px}.sessionline{margin-top:10px;font-size:11px;color:var(--muted);word-break:break-all}
.tabletools{display:flex;gap:7px;align-items:center;margin-bottom:8px;min-height:36px;flex-wrap:wrap}.tabletools input{width:min(370px,38vw);background:#0c0f13;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:8px 10px;outline:none}.tabletools select{background:#0c0f13;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:8px 10px;outline:none}.tabletools .count{font-size:11px;color:var(--muted);white-space:nowrap}.tabletools .spacer{flex:1}.newpill{border-color:#715f38!important;background:#493d24!important;color:#ffd98a!important}.seg{display:flex;gap:3px}.seg button{padding:6px 9px;font-size:11px}.seg button.active{background:#2b4770;border-color:#6487ba}.range button{padding:5px 8px}.tablewrap{flex:1;min-height:0;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:9px;scrollbar-gutter:stable}
table{width:100%;border-collapse:collapse;font-size:13px}thead th{position:sticky;top:0;z-index:2;background:#222933;text-align:left;padding:9px;border-bottom:1px solid var(--line);white-space:nowrap;position:sticky}th{position:relative}th .resizer{position:absolute;right:-2px;top:0;width:6px;height:100%;cursor:col-resize;z-index:4}td{padding:7px 9px;border-bottom:1px solid var(--line2);vertical-align:middle}tr:hover{background:#20262e}tr.pinned{background:#252b20}tr.expandable{cursor:pointer}.user{max-width:310px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.userlink{color:inherit;text-decoration:none;border-bottom:1px dotted #657083;cursor:pointer}.leveltag{display:inline-block;margin-left:4px;color:#8997aa;font-size:10px;vertical-align:1px}.pinmark{color:#e6ca70;margin-right:3px}.msg{white-space:pre-wrap;word-break:break-word;line-height:1.45}.giftimg{width:38px;height:38px;object-fit:contain;border-radius:6px;background:#101318;display:block}.placeholder{display:inline-flex;width:38px;height:38px;align-items:center;justify-content:center;font-size:23px}.giftname{white-space:normal;word-break:break-word}.jp{color:#cbd7e9}.muted{color:var(--muted)}.good{color:var(--good)}.bad{color:var(--bad)}.warn{color:var(--warn)}.typepill{display:inline-flex;align-items:center;border:1px solid currentColor;border-radius:999px;padding:2px 7px;font-size:11px;line-height:1.2;white-space:nowrap}.riskpill{display:inline-flex;align-items:center;border:1px solid currentColor;border-radius:999px;padding:2px 7px;font-size:10px;font-weight:700;white-space:nowrap}.risk-high{color:#ff858f}.risk-medium{color:#f2c56d}tr.row-risk-high{background:rgba(145,45,55,.18)}tr.row-risk-medium{background:rgba(133,103,39,.12)}tr.row-risk-high:hover{background:rgba(145,45,55,.28)}tr.row-risk-medium:hover{background:rgba(133,103,39,.21)}.t-comment{color:var(--comment)}.t-gift{color:var(--gift)}.t-join{color:var(--join)}.t-like{color:var(--like)}.t-share{color:var(--share)}.t-follow{color:var(--follow)}.t-emote_chat{color:var(--emote)}.t-unknown{color:var(--unknown)}
.unrec{display:inline-flex;align-items:center;gap:5px;border:1px solid #8b6634;color:#ffd089;background:#3b3020;border-radius:999px;padding:3px 8px;font-size:11px;cursor:pointer}.emoteDetail{margin-top:6px;padding:7px 9px;border-left:2px solid #8b6634;background:#13171c;color:#c8d0dc;font-size:11px;word-break:break-all}.emotewrap{display:flex;align-items:center;gap:4px;flex-wrap:wrap;min-height:42px}.emoteimg{width:42px;height:42px;object-fit:contain;display:inline-block;vertical-align:middle}.emotefallback{display:inline-flex;align-items:center;justify-content:center;min-width:42px;height:42px;border:1px solid #48586c;border-radius:6px;color:var(--muted);font-size:10px;padding:3px}.nested{background:#12161b}.nested td{padding:0 14px 10px 34px}.nestedbox{border-left:2px solid #48586c;padding:8px 10px;color:#d7dee8}.nestedline{padding:5px 0;border-bottom:1px dashed #303844}.nestedline:last-child{border-bottom:0}.chev{display:inline-block;width:18px;color:#8fa1b7}
.modalback{position:fixed;inset:0;background:rgba(0,0,0,.62);z-index:50;display:flex;align-items:center;justify-content:center;padding:20px}.modal{width:min(720px,96vw);max-height:86vh;overflow:auto;background:#171c22;border:1px solid #3b4654;border-radius:12px;box-shadow:0 24px 70px rgba(0,0,0,.45)}.modalhead{display:flex;align-items:center;justify-content:space-between;padding:13px 15px;border-bottom:1px solid var(--line)}.modalhead h2{font-size:16px;margin:0}.modalhead button{border:0;background:transparent;color:var(--muted);font-size:20px;cursor:pointer}.modalbody{padding:14px}.statgrid{display:grid;grid-template-columns:repeat(3,minmax(120px,1fr));gap:8px}.stat{border:1px solid var(--line);border-radius:8px;padding:9px;background:#11151a}.stat .k{font-size:10px;color:var(--muted)}.stat .v{margin-top:3px;font-size:14px;font-weight:600;word-break:break-word}.modalactions{display:flex;gap:8px;margin-top:12px}.modalactions button{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:7px;padding:8px 10px;cursor:pointer}.empty{padding:28px;color:var(--muted);text-align:center}
.memberCopySample{border-left:3px solid #68d9be;padding:6px 12px;margin:12px 0;background:var(--panel);border-radius:4px}.memberCopySample summary{color:var(--muted);font-size:12px;cursor:pointer}.memberCopySample div{white-space:pre-line;font-size:14px;line-height:1.55}.memberFold{margin:10px 0;border:1px solid var(--line);border-radius:9px;padding:0 14px}.memberFold>summary{padding:10px 0;font-weight:650;cursor:pointer}.memberContent h4{margin:14px 0 5px}.memberChoices{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,235px),1fr));gap:4px 12px}.memberChoices label{display:flex;align-items:center;gap:8px;padding:5px 3px;cursor:pointer}.memberChoices input{accent-color:#68d9be}.memberLimit{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin:12px 0;color:var(--muted)}.memberLimit input{width:60px;margin-left:8px}#memberPage input[aria-invalid=true]{outline:2px solid #ec8a71}.memberSection{min-width:0;margin:14px 0;padding:8px 14px 12px;border:1px solid var(--line);border-radius:9px}.memberSection legend{padding:0 6px;font-weight:700}.memberGrid input[type=color]{height:36px;padding:3px}.memberGrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:11px 16px;margin:14px 0}.memberGrid label{display:flex;flex-direction:column;gap:4px;font-size:13px}.memberGrid input,.memberGrid select{width:100%;min-width:0;padding:8px 9px;border-radius:7px;background:#10151d;color:var(--text);border:1px solid var(--line)}.memberOptions{display:grid;gap:8px;padding:7px 0;font-size:12.5px}.memberOptions label{display:flex;gap:7px;align-items:flex-start}.memberOptions input{margin-top:5px}.memberGrid button{cursor:pointer}@media(max-width:620px){.memberGrid{grid-template-columns:1fr}}
@media(max-width:980px){.app{grid-template-columns:178px 1fr}.summary{grid-template-columns:repeat(2,1fr)}.topbar{flex-wrap:wrap}.topbar input{min-width:260px}.tabletools input{width:42vw}.statgrid{grid-template-columns:repeat(2,1fr)}}
#tablePage{overflow-anchor:none}
#tablePage.follow-layout table{table-layout:fixed;min-width:540px}
#tablePage.follow-layout[data-view=all] table{min-width:760px}
#tablePage.follow-layout td{overflow-wrap:anywhere}
#tablePage.follow-layout th[data-col=time]{width:7em}
#tablePage.follow-layout th[data-col=type],#tablePage.follow-layout th[data-col=moderation]{width:7em}
#tablePage.follow-layout th[data-col=user]{width:22%}
#tablePage.follow-layout th[data-col=qty],#tablePage.follow-layout th[data-col=unit],#tablePage.follow-layout th[data-col=total],#tablePage.follow-layout th[data-col=count],#tablePage.follow-layout th[data-col=like_total]{width:5.5em}
#tablePage.follow-layout th[data-col=gift_img]{width:4em}
#tablePage.follow-layout th[data-col=treasure_events]{width:5em}
#tablePage.follow-layout td>.user{max-width:100%}
.workspace-label{padding:15px 10px 5px;color:#a8b9cc;font-size:11px;font-weight:650;letter-spacing:.06em}.nav{flex:1}.nav button:focus-visible,button:focus-visible,input:focus-visible{outline:2px solid #9dcaff;outline-offset:-2px}.sidebar-bottom{display:none}.tablewrap td,.statgrid{font-variant-numeric:tabular-nums}.topbar{flex-wrap:wrap}.topbar input{min-width:10em}.modal{overscroll-behavior:contain}
@media(max-width:640px){.app{grid-template-columns:110px minmax(0,1fr)}.sidebar .brand{font-size:13px}.nav button{font-size:12px}.content{padding:7px}.summary{grid-template-columns:repeat(2,minmax(0,1fr))}.topbar input{width:100%;min-width:0}.topbar{padding:6px;gap:4px}.sidebar .livebox{margin:4px}.pagehead{flex-wrap:wrap}}
.app{grid-template-rows:auto minmax(0,1fr)}
.instance-tools{grid-column:1/-1;display:flex;flex-wrap:wrap;align-items:center;gap:5px;padding:5px 8px;background:var(--side);border-bottom:1px solid var(--line);min-width:0}
.instance-tools .workspace-label{padding:0 4px;font-size:12px}
.instance-tools button{font:inherit;font-size:13px;line-height:1.3;padding:5px 9px;color:var(--text);background:var(--panel2);border:1px solid var(--line);border-radius:5px;cursor:pointer}
.instance-tools button:hover{border-color:var(--accent)}
.app>.sidebar,.app>.main{height:auto;min-height:0}
.sidebar{overflow:auto}.sidebar .nav{min-height:60px}
</style></head><body>
<div class="app"><header class="instance-tools"><div class="workspace-label" data-i18n="wsManage">实例管理</div><button onclick="optionalSettings()" data-i18n="optTitle">可选线路</button><button onclick="openStorageSettings()" data-i18n="storageSettings">数据路径</button><button onclick="openAuthSettings()" data-i18n="tiktokAuth">监控账号</button><button id="exitBtn" onclick="exitInstance()" data-i18n="exitInstance">退出本实例</button></header>
<aside class="sidebar">
<div class="brand">TikTok LIVE Collector<br><span class="ver">v__VERSION__ · <span data-i18n="instance">实例</span> __INSTANCE__</span></div>
<div class="livebox" onclick="openProcessModal()" title="Instance status"><div class="line"><span id="dot">●</span><span id="statusText">—</span><span style="margin-left:auto;font-size:10px" data-i18n="statusDetails">状态详情</span></div><div class="sourcebox"><div class="sourcerow" id="primarySourceRow"><span id="primarySourceDot" class="sourcedot muted">●</span><span id="primarySourceLabel" class="srcname">—</span><span id="primarySourceState" class="srcstate muted">—</span></div><div class="sourcerow hidden" id="shadowSourceRow"><span id="shadowSourceDot" class="sourcedot muted">●</span><span id="shadowSourceLabel" class="srcname">—</span><span id="shadowSourceState" class="srcstate muted">—</span></div><div class="sourcerow hidden" id="directSourceRow"><span id="directSourceDot" class="sourcedot muted">●</span><span id="directSourceLabel" class="srcname">—</span><span id="directSourceState" class="srcstate muted">—</span></div><div id="auxSourceRows"></div></div><div class="target" id="targetLabel">—</div><div class="instance" id="instanceLabel">—</div></div>
<nav class="nav" id="nav">
<div class="workspace-label" data-i18n="wsLive">直播采集</div><button data-page="dashboard" class="active" onclick="setPage('dashboard')"><span data-i18n="navDashboard">概览</span><span></span></button>
<button data-page="all" onclick="setPage('all')"><span data-i18n="navAll">全部</span><span class="badge" id="b-all">0</span></button>
<button data-page="comment" onclick="setPage('comment')"><span data-i18n="navComment">评论</span><span class="badge" id="b-comment">0</span></button>
<button data-page="gift" onclick="setPage('gift')"><span data-i18n="navGift">礼物</span><span class="badge" id="b-gift">0</span></button>
<button data-page="gift_catalog" onclick="setPage('gift_catalog')"><span data-i18n="navGiftCatalog">礼物目录</span><span></span></button>
<button data-page="treasure_box" onclick="setPage('treasure_box')"><span data-i18n="navTreasure">宝箱</span><span class="badge" id="b-treasure_box">0</span></button>
<button data-page="join" onclick="setPage('join')"><span data-i18n="navJoin">入场</span><span class="badge" id="b-join">0</span></button>
<button data-page="like" onclick="setPage('like')"><span data-i18n="navLike">点赞</span><span class="badge" id="b-like">0</span></button>
<button data-page="share" onclick="setPage('share')"><span data-i18n="navShare">分享</span><span class="badge" id="b-share">0</span></button>
<button data-page="follow" onclick="setPage('follow')"><span data-i18n="navFollow">关注</span><span class="badge" id="b-follow">0</span></button>
<button data-page="tt_system" onclick="setPage('tt_system')"><span data-i18n="navTikTokSystem">TikTok系统</span><span class="badge" id="b-tt_system">0</span></button>
<button data-page="unknown" onclick="setPage('unknown')"><span data-i18n="navUnknown">未识别事件</span><span class="badge" id="b-unknown">0</span></button>
<button data-page="integrity" onclick="setPage('integrity')"><span data-i18n="navIntegrity">完整性</span><span></span></button>
<div class="workspace-label" data-i18n="wsHistory">历史与用户</div><button onclick="openHistory()" data-i18n="history">历史记录</button><button onclick="openHistoryDatabase()" title="全历史数据库 / History DB">历史数据库</button><button onclick="window.open('/mca','_blank')">MCA 历史账本</button><button onclick="openAudience()" title="Audience / User 360" data-i18n="audience">用户总览</button><button onclick="openReports()" data-i18n="reportCenter">报告中心</button><div class="workspace-label" data-i18n="wsProject">投屏</div><button data-page="member" onclick="setPage('member')"><span data-i18n="navMember">成员投屏</span><span></span></button></nav>
<div class="sidebar-bottom" data-i18n-html="multiNote">每个进程使用独立端口和实例编号。<br>同版本/不同版本均可多开。<br>GUI 不进入 TikTok 收包链路。</div></aside>
<main class="main"><div class="topbar"><input id="target" value="" placeholder="@用户名 或 TikTok LIVE URL"><button class="start" id="startBtn" onclick="startCollector()" data-i18n="start">开始采集</button><button class="stop" id="stopBtn" onclick="stopCollector()" data-i18n="stop">停止并保存</button><button onclick="refreshNow(true)" data-i18n="refresh">刷新</button><div class="langswitch"><button data-lang="zh" onclick="setLang('zh')">中文</button><button data-lang="en" onclick="setLang('en')">EN</button><button data-lang="ja" onclick="setLang('ja')">日本語</button></div></div>
<div id="healthBanner" class="healthbar hidden" onclick="openProcessModal()"></div>
<section class="content"><div class="pagehead"><div><h1 id="pageTitle"></h1><div class="sub" id="pageSub"></div></div><div class="follow-state" id="followState"></div></div>
<div id="dashboard"><div class="summary">
<div class="card"><div class="k" data-i18n="sumComments">评论数</div><div class="v" id="d-comments">0</div></div><div class="card"><div class="k" data-i18n="sumCommentUsers">评论用户</div><div class="v" id="d-comment-users">0</div></div><div class="card"><div class="k" data-i18n="sumGiftValue">礼物总价值</div><div class="v" id="d-gift-value">0</div></div><div class="card"><div class="k" data-i18n="sumGiftUsers">送礼用户</div><div class="v" id="d-gift-users">0</div></div><div class="card"><div class="k" data-i18n="sumLikes">点赞总数</div><div class="v" id="d-likes">0</div></div><div class="card"><div class="k" data-i18n="sumShare">分享</div><div class="v" id="d-share-sum">0</div></div><div class="card"><div class="k" data-i18n="sumFollow">关注</div><div class="v" id="d-follow-sum">0</div></div><div class="card"><div class="k" data-i18n="sumTreasure">宝箱</div><div class="v" id="d-treasure-sum">0</div></div><div class="card"><div class="k" data-i18n="sumRate">事件/分钟</div><div class="v" id="d-rate">0</div></div></div>
<div class="integrity-list" id="dashIntegrity">—</div><div class="sessionline" id="sessionLine">—</div></div>
<div class="tabletools hidden" id="tableTools"><div class="seg" id="subtabs"></div><div class="seg range hidden" id="rangeTabs"><button data-range="all" onclick="setRange('all')"></button><button data-range="10" onclick="setRange('10')"></button><button data-range="30" onclick="setRange('30')"></button></div><input id="searchBox"><button onclick="clearSearch()" data-i18n="clear">清空</button><span class="count" id="visibleCount"></span><button id="toggleLikesBtn" class="hidden" onclick="toggleAllLikes()"></button><button id="collapseBtn" class="hidden" onclick="collapseAll()" data-i18n="collapseAll">全部收起</button><button id="treasureWindowBtn" class="hidden" onclick="openTreasureWindow()" data-i18n="treasureWindow">投屏小窗</button><button onclick="exportCurrentView()" data-i18n="exportView">导出当前视图</button><span class="spacer"></span><button class="newpill hidden" id="newPill" onclick="jumpLatest()"></button></div>
<div id="timedGiftBar" class="hidden" style="margin:0 0 10px;padding:12px;border:1px solid #303844;border-radius:9px;background:#151a21;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><button id="timedGiftStartBtn" onclick="startTimedGifts()">开始计时</button><button id="timedGiftStopBtn" onclick="stopTimedGifts()">停止</button><label class="muted">自动停止(分钟) <input id="timedGiftMinutes" type="number" min="0" step="0.5" value="0" style="width:78px;background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:6px;padding:7px"></label><select id="timedGiftSort" onchange="setTimedGiftSort(this.value)" style="background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:6px;padding:7px"><option value="time">按时间</option><option value="users">按用户金额</option><option value="gifts">按礼物总金额</option><option value="gift_qty">按礼物总数量</option></select><button onclick="openGiftTimerWindow()">投屏小窗</button><span id="timedGiftState" class="muted"></span><span class="spacer"></span><b id="timedGiftTotal" style="font-size:18px">总额 0</b></div>
<div id="tablePage" class="tablewrap hidden"><table><thead><tr id="theadRow"></tr></thead><tbody id="rows"></tbody></table><div class="empty hidden" id="empty" data-i18n="noData">暂无数据</div></div>
<div id="giftCatalogPage" class="hidden">
<div class="integrity-list" id="giftCatalogStatus">—</div>
<div class="tabletools" style="margin-top:8px"><button onclick="manualGiftCatalogUpdate()" data-i18n="giftUpdateNow">立即更新</button><input id="giftCatalogSearch" data-i18n-placeholder="giftCatalogSearch" placeholder="筛选：日语 / 英文 / ID"><select id="giftCatalogSort"><option value="price_desc" data-i18n="giftSortPriceDesc">价格：高→低</option><option value="price_asc" data-i18n="giftSortPriceAsc">价格：低→高</option><option value="id_asc" data-i18n="giftSortIdAsc">ID：小→大</option><option value="id_desc" data-i18n="giftSortIdDesc">ID：大→小</option><option value="ja_asc" data-i18n="giftSortJa">日语名</option><option value="en_asc" data-i18n="giftSortEn">英文名</option><option value="observed_first" data-i18n="giftSortSeen">本场已见优先</option><option value="missing_ja" data-i18n="giftSortMissingJa">缺少日语名优先</option></select><span class="count" id="giftCatalogCount"></span></div>
<div class="tablewrap" style="height:calc(100vh - 250px)"><table><thead><tr><th data-i18n="image">图片</th><th>日本語</th><th>English</th><th>gift_id</th><th data-i18n="unit">单价</th><th data-i18n="giftSource">来源</th><th data-i18n="giftObserved">本场已见</th></tr></thead><tbody id="giftCatalogRows"></tbody></table><div class="empty hidden" id="giftCatalogEmpty" data-i18n="noData">暂无数据</div></div>
</div>
<div id="integrityPage" class="hidden"><div class="integrity-grid"><div class="card"><div class="k">All</div><div class="v" id="i-all">0</div></div><div class="card"><div class="k">Raw</div><div class="v" id="i-raw">0</div></div><div class="card"><div class="k">Clean</div><div class="v" id="i-clean">0</div></div></div><div class="integrity-list" id="integrityDetail">—</div></div>
<div id="memberPage" class="hidden" style="overflow:auto;min-height:0;flex:1;padding:2px 0 14px">
<div class="card" style="max-width:850px;line-height:1.75">
<div style="font-weight:700;font-size:18px" data-member-i18n="heading">成员投屏窗口设置</div>
<div class="muted" data-member-i18n="description">原生透明投屏窗口从本页打开，可拖到第二屏幕。背景真正透视桌面，观众名字和文字保持清晰。</div>
<div class="tabletools" style="margin-top:12px">
<button type="button" onclick="openMemberWindow()" style="background:#285aa8" data-member-i18n="open">打开透明成员投屏</button>
<button type="button" onclick="closeMemberWindow()">关闭投屏窗口</button>
<button type="button" id="memberShowPosition" onclick="toggleMemberPositioning(true)" style="background:#166a7a">显示定位框</button>
<button type="button" id="memberHidePosition" onclick="toggleMemberPositioning(false)">隐藏定位框</button>
<button type="button" onclick="saveMemberSettings()" data-member-i18n="save">保存设置</button>
<span class="muted">修改后自动保存并即时应用</span>
</div><div id="memberFeedStatus" class="muted" style="font-size:12px;margin:8px 0">投屏状态：尚未打开</div><div class="muted" id="memberPositionHelp" style="margin:6px 0 9px;font-size:12px">没有观众提醒时，点“显示定位框”就能看到窗口边界。拖动调整位置或大小，完成后点“隐藏定位框”，平时恢复全透明，只有大哥入场才显示提醒。</div><div id="memberNotice" class="muted"></div>







<fieldset class="memberSection memberContent"><legend data-member-i18n="contentTitle">卡片显示什么</legend>
 <label><input id="memberConcise" type="checkbox"> <span data-member-i18n="conciseMode">成员速读（昵称、等级、回访和重复入场）</span></label><h4 data-member-i18n="currentTitle">身份与本场活动</h4><div class="memberChoices"><label><input id="memberUL" type="checkbox" checked> <span data-member-i18n="userLvl">显示用户等级</span></label><label><input id="memberFL" type="checkbox"> <span data-member-i18n="fanLvl">显示粉丝团等级</span></label><label><input id="memberFirst" type="checkbox" checked> <span data-member-i18n="first">显示实际触发投屏的事件及其时间</span></label><label><input id="memberShowCategory" type="checkbox" checked> <span data-member-i18n="showCategory">卡片显示回访分类标签</span></label></div>
 <h4 data-member-i18n="pastTitle">这位观众的历史</h4><div class="memberChoices"><label><input id="memberRecentFrequency" type="checkbox" checked> <span data-member-i18n="recentFrequency">频率：近期场数</span></label><label><input id="memberTotalFrequency" type="checkbox" checked> <span data-member-i18n="totalFrequency">频率：累计场数</span></label><label><input id="memberMcaObject" type="checkbox"> <span data-member-i18n="mcaObject">最近一次可确认的玩法与送礼对象</span></label><label><input id="memberMcaActivity" type="checkbox"> <span data-member-i18n="mcaActivity">早期有送礼的日期（已确认身份）</span></label><label><input id="memberShowFrequency" type="checkbox" checked> <span data-member-i18n="showFrequency">显示历史场次数与统计窗口内场次数</span></label><label><input type="checkbox" id="memberInteractionSessions"> <span data-member-i18n="interactionSessions">近期开口评论和送礼的场数</span></label><label><input id="memberShowLastComment" type="checkbox"> <span data-member-i18n="showLastComment">显示历史最后一条可用评论</span></label><label><input type="checkbox" id="memberEarliest"> <span data-member-i18n="earliest">最早留下记录的日期</span></label><label><input id="memberPrev" type="checkbox" checked> <span data-member-i18n="previous">显示上次被记录时间（不是离房时间）</span></label><label><input id="memberStats" type="checkbox" checked> <span data-member-i18n="stats">显示上次场次评论、礼物及宝箱数量</span></label><label><input id="memberUnknown" type="checkbox" checked> <span data-member-i18n="unknown">历史缺失时提示未记录（不说新粉丝）</span></label></div>
 <details id="memberCopySample" class="memberCopySample" open><summary data-member-i18n="copySample">文案示例 · 模拟观众</summary><div id="memberCopyText"></div></details>
 <div class="memberLimit"><label>正文最多显示行数<input id="memberCardBodyLines" type="number" min="1" max="7" value="3"></label><small data-member-i18n="lineHelp">换行也占一行。空间不足时优先显示本次触发和来访频率。</small></div><div class="tabletools" style="flex-wrap:wrap;gap:7px;margin-top:8px">
<button type="button" onclick="styleSample('held')" data-member-i18n="heldSample">固定长昵称测试卡</button>
<button type="button" onclick="styleSample('scroll')" data-member-i18n="stackSample">看多人连续入场</button>
<button type="button" onclick="clearMemberPreview()" data-member-i18n="testClear">清除模拟卡片</button>
</div><div id="styleSampleStatus" class="muted" role="status"></div></fieldset><details class="memberFold"><summary data-member-i18n="filterTitle">谁会触发提醒</summary><div class="memberGrid">
<label><span data-member-i18n="minLevel">用户等级达到</span><input type="number" id="memberMinLevel" min="0" max="100" value="25"></label>
<label><span data-member-i18n="fanThreshold">粉丝团等级达到（可选）</span><input type="number" id="memberMinFan" min="0" max="100" value="10"></label>
<label><span data-member-i18n="levelLogic">两个等级条件组合</span><select id="memberLogic"><option value="or" data-member-i18n="either">满足任一</option><option value="and" data-member-i18n="both">必须全部满足</option></select></label>
</div><div style="margin-top:13px;font-weight:700;font-size:15px" data-member-i18n="vipHeading">重点来访分类与查询规则</div>
<div class="muted" data-member-i18n="vipHint">历史查询优先执行；查完后一次性显示完整投屏卡片。首次记录只代表已导入数据内首次，不代表现实中首次来访。</div>
<div class="memberGrid" style="margin:10px 0">
<label><span data-member-i18n="longDays">久未回访：超过多少天</span><input id="memberLongDays" type="number" min="1" max="3650" value="14"></label>
<label><span data-member-i18n="frequentWindow">常客统计窗口（天）</span><input id="memberFrequentWindow" type="number" min="1" max="365" value="30"></label>
<label><span data-member-i18n="frequentMin">常客至少出现多少场</span><input id="memberFrequentMin" type="number" min="2" max="366" value="4"></label>
<label><span data-member-i18n="historyTimeout">历史查询超时（秒）</span><input id="memberHistoryTimeout" type="number" min="2" max="15" value="5"></label>
<label><span data-member-i18n="historyFail">查库失败时的投屏策略</span><select id="memberHistoryFail"><option value="suppress" data-member-i18n="failSuppress">暂不投屏（默认）</option><option value="show_unavailable" data-member-i18n="failShow">显示历史暂不可用（不伪造）</option></select></label>
</div>
<div class="memberOptions" style="margin:5px 0 9px">
<label><input id="memberCatUnrecorded" type="checkbox" checked> <span data-member-i18n="catUnrecorded">显示：在数据库中首次被记录的观众</span></label>
<label><input id="memberCatLong" type="checkbox" checked> <span data-member-i18n="catLong">显示：久未回访的大哥</span></label>
<label><input id="memberCatFrequent" type="checkbox" checked> <span data-member-i18n="catFrequent">显示：经常来的常客</span></label>
<label><input id="memberCatReturning" type="checkbox" checked> <span data-member-i18n="catReturning">显示：其他回访的大哥</span></label>



</div>
<div class="memberOptions">
<label><input id="memberFanEnabled" type="checkbox"> <span data-member-i18n="enableFan">启用粉丝团等级门槛</span></label>
<label><input id="memberHistoryLevel" type="checkbox"> <span data-member-i18n="historyLevel">当前等级未知时，允许按历史等级候选补判（标注历史值）</span></label>






<div style="margin-top:8px;font-weight:700;font-size:14px" data-member-i18n="triggerHeading">哪些事件可以让成员投屏显示</div>
<div class="muted" data-member-i18n="triggerHint">默认仅入场；未勾选事件只延长已有卡片和维持历史缓存，不会单独触发弹窗。</div>
<div class="memberTriggers" style="display:flex;flex-wrap:wrap;gap:8px 18px;margin:5px 0 10px">
<label><input type="checkbox" data-member-trigger="join" checked> <span data-member-i18n="triggerJoin">入场</span></label>
<label><input type="checkbox" data-member-trigger="comment"> <span data-member-i18n="triggerComment">评论</span></label>
<label><input type="checkbox" data-member-trigger="emote_chat"> <span data-member-i18n="triggerEmote">表情评论</span></label>
<label><input type="checkbox" data-member-trigger="gift"> <span data-member-i18n="triggerGift">送礼</span></label>
<label><input type="checkbox" data-member-trigger="like"> <span data-member-i18n="triggerLike">点赞</span></label>
<label><input type="checkbox" data-member-trigger="share"> <span data-member-i18n="triggerShare">分享</span></label>
<label><input type="checkbox" data-member-trigger="follow"> <span data-member-i18n="triggerFollow">关注</span></label>
<label><input type="checkbox" data-member-trigger="treasure_box"> <span data-member-i18n="triggerTreasure">宝箱相关</span></label>
</div>
<label><input id="memberRepeatJoins" type="checkbox" checked> <span data-member-i18n="repeatJoins">同一重点用户再次入场，重新投屏提醒（默认开启）</span></label>
<label><span data-member-i18n="duplicateJoin">无消息ID的重复入场广播合并窗口（秒，默认 2；不限制不同ID的真实再次入场）</span><input id="memberDuplicateJoin" type="number" min="0" max="10" value="2" style="width:95px"></label>
<label><input id="memberRepeatTrigger" type="checkbox"> <span data-member-i18n="repeatTrigger">评论、礼物、点赞等其他勾选事件允许重复投屏（默认关闭）</span></label>
<label><span data-member-i18n="repeatCooldown">其他事件重复投屏最短间隔（秒）</span><input id="memberRepeatCooldown" type="number" min="5" max="600" value="60" style="width:95px"></label>
<label><input id="memberActivity" type="checkbox" checked> <span data-member-i18n="refresh">用户继续互动时，延长其卡片显示时间</span></label>

</div>
</details>
<details class="memberFold"><summary data-member-i18n="motionTitle">停留时间与滚动</summary><div class="memberGrid"><label><span data-member-i18n="duration">其他符合条件的观众停留（秒）</span><input id="memberDuration" type="number" min="2" max="60" value="12"></label>
<label><span data-member-i18n="maxCards">同屏最多显示几位观众</span><input id="memberMaxCards" type="number" min="1" max="7" value="3"></label>
<label><span data-member-i18n="scrollDirection">新提醒从哪边进入</span><select id="memberScrollDirection"><option value="down" data-member-i18n="scrollDown">从上方滑入，新提醒排在最上面</option><option value="up" data-member-i18n="scrollUp">从下方滑入，已有提醒向上滚</option></select></label>
<label><span data-member-i18n="scrollSpeed">每次滚动用时（毫秒）</span><input id="memberScrollSpeed" type="number" min="120" max="2000" step="1" value="520"></label>
<label><span data-member-i18n="scrollGap">提醒之间的间距（像素）</span><input id="memberScrollGap" type="number" min="0" max="30" value="9"></label>
</div><div style="font-size:14px;font-weight:800;margin:12px 0 4px" data-member-i18n="durationRulesTitle">不同等级，停留不同秒数</div>
<div class="muted" data-member-i18n="durationRulesHelp">从高到低判断，符合多档时使用最高等级那档；停留时间从滑入完成后计算。没人符合时使用上面的普通停留秒数。</div>
<div id="memberDurationRules" style="display:flex;flex-direction:column;gap:6px;margin:9px 0"></div>
<button type="button" onclick="addMemberDurationRule()" data-member-i18n="addRule">+ 再加一档等级</button>
<div style="margin:12px 0 4px" class="muted" data-member-i18n="scrollNote">新提醒自动滚入，旧提醒自动挪开。来得太密时排队，不用手动翻页。</div></details>
<details class="memberFold"><summary data-member-i18n="displayTitle">窗口、字体与透明度</summary><fieldset class="memberSection"><legend data-member-i18n="geometryGroup">窗口大小与缩放</legend><div class="memberGrid">
<label><span data-member-i18n="width">投屏窗口宽度（像素）</span><input id="memberWindowWidth" type="number" min="320" max="4096" step="1" value="780"></label>
<label><span data-member-i18n="height">投屏窗口高度（像素）</span><input id="memberWindowHeight" type="number" min="220" max="4096" step="1" value="480"></label>
<label><span data-member-i18n="scale">成员显示内容缩放（%）</span><input id="memberDisplayScale" type="number" min="60" max="400" step="1" value="100"></label>
<label>拖动窗口边框时<select id="memberResizeMode"><option value="frame">仅调整外框（字号不变）</option><option value="proportional">整体等比例缩放（外框和文字）</option></select></label>
</div><div class="tabletools" style="margin-top:9px;gap:6px;flex-wrap:wrap">
<button type="button" onclick="setMemberSize(420,270)" data-member-i18n="presetSmall">小窗 420×270</button>
<button type="button" onclick="setMemberReadablePreset()" data-member-i18n="presetReadable">清晰紧凑 780×300（推荐）</button>
<button type="button" onclick="setMemberSize(780,480)" data-member-i18n="presetDefault">标准 780×480</button>
<button type="button" onclick="setMemberSize(1100,650)" data-member-i18n="presetLarge">大窗 1100×650</button>
<button type="button" onclick="applyMemberSize()" data-member-i18n="applySize">将大小应用到已打开窗口</button>
</div><div class="muted" style="margin:4px 0 9px" data-member-i18n="sizeHint">也可直接拖动投屏窗口边缘调整大小，窗口尺寸不影响操作员界面。</div>
</fieldset><label><input id="memberRememberSize" type="checkbox" checked> <span data-member-i18n="rememberSize">记住手动拖动边缘后的窗口大小，下次打开沿用</span></label><fieldset class="memberSection"><legend data-member-i18n="typeGroup">卡片文字与排版</legend>

<div class="memberGrid">
<label><span data-member-i18n="language">投屏窗口语言</span><select id="memberLang"><option value="ja">日本語</option><option value="zh">中文</option><option value="en">English</option></select></label>
<label><span data-member-i18n="displayTheme">投屏美术风格</span><select id="memberTheme"><option value="studio" data-member-i18n="themeStudio">演播室 · 深色柔和</option><option value="minimal" data-member-i18n="themeMinimal">极简 · 轻量灰白</option><option value="neon" data-member-i18n="themeNeon">流光 · 紫色强调</option></select></label>
<label>昵称字号（像素，随整体缩放）<input id="memberNameFontSize" type="number" min="12" max="64" value="28"></label>
<label>昵称颜色<input id="memberNameColor" type="color" value="#ffffff"></label>
<label>等级与身份字号（像素，随整体缩放）<input id="memberMetaFontSize" type="number" min="12" max="48" value="16"></label>
<label>身份说明颜色<input id="memberMetaColor" type="color" value="#bcd3dc"></label>
<label>内容正文字号（像素，随整体缩放）<input id="memberBodyFontSize" type="number" min="12" max="64" value="19"></label>
<label>内容正文颜色<input id="memberBodyColor" type="color" value="#ebf0f6"></label>
<label>文字风格<select id="memberTextStyle"><option value="standard">标准清晰</option><option value="bold">正文加粗</option><option value="outline">黑色描边</option></select></label>
<label>单张卡片额外高度（像素）<input id="memberCardExtraHeight" type="number" min="0" max="240" value="0"></label>
<label>昵称最多显示行数<input id="memberCardNameLines" type="number" min="1" max="4" value="2"></label>

</div></fieldset><div class="card" style="border:1px solid #4b6283;margin:13px 0 10px;padding:12px">
<div style="font-size:16px;font-weight:800" data-member-i18n="opacityHeading">透明投屏：背景与文字独立设置</div>
<div class="muted" data-member-i18n="opacityHint">这是 Windows 原生透明窗口，不再有浏览器白底。背景设 0% 就完全透出桌面，文字设 100% 仍保持清晰。</div>
<div class="memberGrid" style="margin-top:10px">


<label><span data-member-i18n="idleBackgroundOpacity">空闲：背景可见度（%）</span><input id="memberIdleBgOpacity" type="range" min="0" max="100" value="0" oninput="this.nextElementSibling.textContent=this.value+'%'"><output>100%</output></label>
<label><span data-member-i18n="activeBackgroundOpacity">有提醒：卡片背景可见度（%）</span><input id="memberActiveBgOpacity" type="range" min="0" max="100" value="0" oninput="this.nextElementSibling.textContent=this.value+'%'"><output>95%</output></label>
<label><span data-member-i18n="idleContentOpacity">空闲：文字可见度（%）</span><input id="memberIdleContentOpacity" type="range" min="0" max="100" value="100" oninput="this.nextElementSibling.textContent=this.value+'%'"><output>100%</output></label>
<label><span data-member-i18n="activeContentOpacity">有提醒：名字与文字可见度（%）</span><input id="memberActiveContentOpacity" type="range" min="0" max="100" value="100" oninput="this.nextElementSibling.textContent=this.value+'%'"><output>100%</output></label>
<label><span data-member-i18n="textPlateOpacity">文字后面的深色底条（%）</span><input id="memberTextPlateOpacity" type="range" min="0" max="100" value="82" oninput="this.nextElementSibling.textContent=this.value+'%'"><output>82%</output></label>
</div>
<div class="muted" style="margin-top:8px" data-member-i18n="opacityNote">窗口其余地方始终透明；文字后面的窄底条只保护可读性，可单独关掉。</div>
</div></details>
<details class="memberFold"><summary data-member-i18n="simulationTitle">模拟情景与规则测试</summary><div class="card" style="border:1px solid #b88d41;background:#241f18;margin:12px 0 14px;padding:12px">
<div style="font-size:16px;font-weight:800;color:#ffe2a3" data-member-i18n="testHeading">成员窗口 · 模拟投屏测试</div>
<div class="muted" data-member-i18n="testHint">无需直播或真人入场。模拟数据只在两个浏览器窗口传递，不进入采集、统计或历史数据库；支持测试未保存的页面设置。</div>
<div class="memberGrid" style="margin-top:9px">
<label><span data-member-i18n="testScenario">模拟历史场景</span><select id="memberTestScenario">
<option value="unrecorded" data-member-i18n="testUnrecorded">历史库首次记录</option>
<option value="long_absence" data-member-i18n="testLong">久未回访</option>
<option value="frequent" selected data-member-i18n="testFrequent">经常来的常客</option>
<option value="historical" data-member-i18n="testHistorical">仅历史等级达标</option>
<option value="returning" data-member-i18n="testReturning">普通回访</option>
<option value="partial" data-member-i18n="testPartial">历史信息不完整</option>
<option value="unavailable" data-member-i18n="testUnavailable">模拟历史查询失败</option>
</select></label>
<label><span data-member-i18n="testKind">模拟触发事件</span><select id="memberTestKind">
<option value="join" data-member-i18n="triggerJoin">入场</option><option value="comment" data-member-i18n="triggerComment">评论</option>
<option value="gift" data-member-i18n="triggerGift">送礼</option><option value="like" data-member-i18n="triggerLike">点赞</option>
<option value="emote_chat" data-member-i18n="triggerEmote">表情评论</option><option value="share" data-member-i18n="triggerShare">分享</option><option value="follow" data-member-i18n="triggerFollow">关注</option>
<option value="treasure_box" data-member-i18n="triggerTreasure">宝箱相关</option>
</select></label>
<label><span data-member-i18n="testName">模拟昵称</span><input id="memberTestName" value="" placeholder="留空则按投屏语言显示" maxlength="80" autocomplete="off"></label>
<label><span data-member-i18n="testLevel">模拟用户等级（留空=未知）</span><input id="memberTestLevel" type="number" min="0" max="100" value="35" placeholder="—"></label>
<label><span data-member-i18n="testFan">模拟粉丝等级（留空=未知）</span><input id="memberTestFan" type="number" min="0" max="100" value="15" placeholder="—"></label>
<label><span data-member-i18n="testJoinCount">模拟本场第几次入场</span><input id="memberTestJoinCount" type="number" min="1" max="999" value="2"></label>
</div>
<label style="display:block;margin:6px 0"><input id="memberTestHold" type="checkbox" checked> <span data-member-i18n="testHold">保持测试卡片显示，方便调整窗口大小、语言和布局</span></label>
<div class="tabletools" style="gap:7px;flex-wrap:wrap;margin:8px 0">
<button type="button" onclick="sendMemberPreview(false)" style="background:#266e55" data-member-i18n="testRules">按当前条件测试投屏</button>
<button type="button" onclick="sendMemberPreview(true)" data-member-i18n="testForce">强制预览外观（忽略筛选门槛）</button>
<button type="button" onclick="clearMemberPreview()" data-member-i18n="testClear">清除模拟卡片</button>
<button type="button" onclick="sendMemberScrollTest()" style="background:#1d5c87" data-member-i18n="testScroll">▶ 连续模拟6位大哥入场，观看滚动</button>
<button type="button" onclick="sendMemberRepeatTest()" style="background:#365474" data-member-i18n="testRepeat">▶ 模拟同一人入场、评论、送礼、点赞，再次入场</button>
</div>
<div id="memberTestNotice" class="muted" role="status" aria-live="polite" data-member-i18n="testReady">模拟不会产生真实入场或写入数据库。</div>
</div></details>
<details id="memberAlertHistory" class="card" style="margin:12px 0;padding:12px">
<summary style="cursor:pointer;font-weight:700">投屏提醒历史 <span id="memberHistoryCount" class="muted"></span></summary>
<div class="muted" style="margin:8px 0">保留最近 1000 次真实提醒，重启后可查看。同一卡片更新合并；重新弹出另记一条；测试卡片不记入。记录代表已发出投屏内容，不代表 Windows 绘制确认。</div>
<input id="memberHistorySearch" placeholder="搜索昵称、用户 ID 或内容" style="width:95%;margin:6px 0" oninput="renderMemberHistory()">
<div id="memberHistoryList" style="max-height:340px;overflow:auto" aria-live="off">正在读取…</div>
<button id="memberHistoryMore" type="button" onclick="memberHistoryLimit+=100;renderMemberHistory()">显示更多</button>
</details><p class="muted" data-member-i18n="safety">首次出现按稳定平台用户 ID 判断；历史数据异步读取、缺失留白、重复入场默认再次提醒；重复广播合并。投屏窗口不显示内部管理按钮或完整私人历史。</p>
</div></div>
</section></main></div>
<div id="modalBack" class="modalback hidden" onclick="if(event.target===this)closeModal()"><div class="modal"><div class="modalhead"><h2 id="modalTitle"></h2><button onclick="closeModal()">×</button></div><div class="modalbody" id="modalBody"></div></div></div>
<script>
const I18N={
zh:{instance:"实例",statusDetails:"状态详情",navDashboard:"概览",navAll:"全部",navComment:"评论",navGift:"礼物",navGiftCatalog:"礼物目录",navTreasure:"宝箱",navJoin:"入场",navLike:"点赞",navShare:"分享",navFollow:"关注",navEmote:"专属表情",navUnknown:"未识别事件",navTikTokSystem:"TikTok系统",storageSettings:"数据路径",tiktokAuth:"监控账号",authTitle:"TikTok 监控账号",authEnabled:"已登录监控账号 · 登录 WebSocket",authAccount:"当前监控账号",authIdentityUnknown:"身份暂未识别（不影响登录）",authShadow:"匿名数据线路",sourcePrimaryAuth:"登录监控线路",sourcePrimaryAnon:"匿名主线路",sourceConnected:"已连接",sourceConnecting:"连接中",sourceReconnecting:"重连中",sourceStopped:"已停止",sourceError:"异常",sourceDisabled:"未启用",sourceUnavailable:"本场不可用",sourceWorkerRunning:"进程正常",sourceAccount:"账号",sourceHost:"Host",sourcePrimary:"主线路",sourceShadow:"匿名数据线路",sourceDirect:"直连数据线路 · PirateTok",healthDirectMissing:"直连数据线路未启动",healthDirectNotNormal:"直连数据线路：{state}",authAnonymous:"未登录监控账号 · 匿名 WebSocket",authWhy:"建议用一个普通私人/备用账号专门监控，不要用正在直播的账号。只要这个账号能正常观看目标直播即可。",authWarning:"扫码成功后，Collector 只提取 sessionid 和 tt-target-idc，并用 Windows DPAPI 加密保存 sessionid。建立登录 WebSocket 时，TikTokLive 会把这两个凭据发送给签名服务 api.eulerstream.com。",authNeverShare:"不需要手动找 Cookie，也不要把 sessionid 发到聊天、日志或截图。扫码浏览器使用一次性临时配置，成功后自动关闭并删除。",authAck:"继续扫码登录？请先在手机 TikTok 切到准备拿来监控的普通私人/备用账号。登录凭据之后会用于建立登录态 WebSocket，并发送给 api.eulerstream.com 进行签名。",authQrStart:"扫码登录监控账号",authQrCancel:"取消扫码",authQrHint:"点击后会自动打开 Edge/Chrome 的 TikTok 官方二维码页面；手机扫码并确认后，程序自动完成，其余不用管。",authQrLaunching:"正在打开 TikTok 扫码页面…",authQrWaiting:"等待手机扫码并确认…",authQrSuccess:"扫码成功，监控账号已保存。现在直接开始采集即可。",authQrError:"扫码登录失败",authAdvanced:"高级：手动 Cookie（一般不用）",authSave:"手动保存并启用",authDisable:"退出 / 换监控账号",authBusy:"采集中不能切换监控账号。请先停止并保存。",authSessionPlaceholder:"sessionid",authStoredPlaceholder:"已加密保存；修改时重新输入",authReenter:"要手动覆盖现有认证，请重新输入 sessionid。",treasureWindow:"投屏小窗",pageTikTokSystem:"TikTok系统消息",subTikTokSystem:"TikTok LIVE 房间原生系统提示、通知与横幅。与 Collector 自身连接状态分开。",storageTitle:"数据存放位置",storageCurrent:"当前数据目录",storageDefault:"恢复版本内默认",storageApply:"保存并使用",storageHint:"默认仍使用当前版本目录内 data；一旦改过，将在同一父目录下的后续版本持续继承，直到再次修改。",storageBusy:"采集中不能切换数据目录。请先停止并保存。",portal:"Portal",portalIncomplete:"Portal（仅收到关闭事件）",normalTreasure:"普通宝箱",totalSpend:"宝箱金额",legacyPortalTotal:"旧版Portal总额",legacyCompat:"旧版兼容",protocolAmount:"协议金额",treasurePool:"协议明细",treasureUnknown:"未知 ⚠",treasureAmountStats:"{records} 个宝箱记录 · {known} 个有金额 · {unknown} 个金额未知",promotionCoins:"触达 / 领取",recipients:"领取人数",navIntegrity:"完整性",navMember:"成员投屏",multiNote:"每个进程使用独立端口和实例编号。<br>同版本/不同版本均可多开。<br>GUI 不进入 TikTok 收包链路。",history:"历史记录",historyReadOnly:"历史数据 · 只读",livePage:"实时页面",start:"开始采集",stop:"停止并保存",refresh:"刷新",exitInstance:"退出本实例",sumComments:"评论数",sumCommentUsers:"评论用户",sumGiftValue:"礼物总价值",sumGiftUsers:"送礼用户",sumLikes:"点赞总数",sumShare:"分享",sumFollow:"关注",sumTreasure:"宝箱记录",sumRate:"事件/分钟",clear:"清空",collapseAll:"全部收起",exportView:"导出当前视图",noData:"暂无数据",searchPlaceholder:"全局筛选：用户 / 评论 / 礼物名 / ID…",detail:"明细",userRank:"用户排行",byUser:"按用户",byGift:"按礼物",allRange:"全部",min10:"近10分钟",min30:"近30分钟",showLikes:"显示点赞",hideLikes:"隐藏点赞",unrecognized:"不可识别",details:"展开",autoLatest:"自动跟随最新",autoPaused:"自动跟随暂停（{s}s）",newEvents:"有新事件 {n} · 回到底部",statusIdle:"未开始",statusStarting:"正在连接",statusRunning:"采集中",statusReconnecting:"正在重连",statusRetryStarting:"连接未成功，正在重试",initialWait:"等待 {s} 秒",statusStopping:"正在停止",statusStoppingWait:"正在结束本场并准备等待下一场",statusWaitingNext:"等待下一场直播",statusStartingNext:"检测到新场次，正在启动",statusEnded:"本场已结束",statusStopped:"已停止",statusError:"错误",reconnectAttempt:"第 {n} 次",reconnectDowntime:"断线 {s} 秒",pageDashboard:"概览",subDashboard:"当前直播采集状态",pageAll:"全部事件",subAll:"完整事件视图；点赞默认隐藏，可手动切换",pageComment:"评论",subComment:"评论明细与用户评论排行",pageGift:"礼物",subGift:"礼物明细、按用户与按礼物汇总",pageGiftCatalog:"礼物目录",subGiftCatalog:"启动时自动更新，也可手动更新；异常时保留上次成功缓存。",pageTreasure:"宝箱",subTreasure:"同一 TreasureBoxID 合并为一个宝箱对象显示；点击展开完整事件生命周期，底层事件不丢失。",pageJoin:"入场",subJoin:"JoinEvent",pageLike:"点赞",subLike:"点赞明细与用户点赞总数排行",pageShare:"分享",pageFollow:"关注",pageEmote:"专属表情",pageUnknown:"未识别事件",pageIntegrity:"完整性",subIntegrity:"All / Raw / Clean 与人看层差异",time:"时间",type:"类型",user:"用户",comment:"评论",content:"内容 / 礼物",image:"图片",quantity:"数量",unit:"单价",totalValue:"总价值",eventLikes:"3秒点赞",tiktokTotal:"TikTok累计值",giftCount:"礼物总件数",giftValue:"礼物总价值",commentCount:"评论数",likeCount:"点赞总数",giftName:"礼物",treasureId:"宝箱ID",treasureDiamonds:"钻石数",treasurePeople:"领取人数",treasureOpen:"开启时间",treasureBiz:"业务类型",treasureCount:"宝箱数",treasureEvents:"事件数",treasureFirst:"首次事件",treasureLater:"后续事件 #{n}",treasureFullFields:"完整字段",treasureObjectsEvents:"{boxes} 个宝箱 / {events} 个事件",expand:"点击展开",visible:"显示 {a} / {b}",pageCount:"本页 {n} 条",session:"会话目录",guiRecent:"GUI 仅保留最近 {n} 条用于明细显示；完整历史和排行榜统计仍使用本次会话已读数据。",processTitle:"当前实例状态",healthNormal:"正常",healthWarn:"降级",healthBad:"异常",healthNotFull:"当前不是完全正常状态",healthPrimaryNotNormal:"主线路：{state}",healthShadowMissing:"匿名数据线路未启动",healthShadowNotNormal:"匿名数据线路：{state}",healthShadowRecovered:"匿名数据线路本场曾断线 {n} 次，当前已恢复",healthPrimaryRecovered:"主线路本场曾断线 {n} 次，当前已恢复",healthAvailabilityOk:"可用性：主线路仍可采集",healthAvailabilityRisk:"可用性：主线路采集受影响",healthIntegrityFull:"完整性：双线路完整",healthIntegrityPartial:"完整性：双线路不完整/本场曾降级",healthClickDetails:"点击查看详细状态",healthV3Current:"V3 多源完整性当前未达完全健康",healthV3Historical:"本场曾发生数据源/完整性异常，已保留事件记录",healthV3Coverage:"双源强ID覆盖率 {r}",healthV3Pipeline:"V3 管道异常：{e}",healthProcessBad:"进程或文件写入异常",healthProcessWarn:"实例负载或GUI积压异常",pid:"PID",port:"端口",uptime:"运行时间",cpu:"CPU",memory:"进程内存",memoryPct:"进程内存占比",systemMemory:"整机内存",threads:"线程数",diskRead:"磁盘读取",diskWrite:"磁盘写入",lastEvent:"最近事件",eventRate:"事件/分钟",lag:"GUI读取积压",files:"文件大小",pin:"关注此用户",unpin:"取消关注",viewActivity:"查看该用户全部活动",userCard:"用户卡片",firstSeen:"首次出现",lastSeen:"最后出现",giftTypes:"礼物种类",joins:"入场",shares:"分享",follows:"关注",close:"关闭",exitConfirm:"退出当前这个 Collector 实例？\n只会关闭本网页对应的实例，不影响其他已打开版本/实例。",exited:"当前实例已退出。其他 Collector 实例不会受影响，可以关闭这个标签页。",guiError:"GUI读取错误",exportEmpty:"当前没有可导出的表格内容",giftUpdateNow:"立即更新",giftCatalogSearch:"筛选：日语 / 英文 / ID",giftSource:"来源",giftObserved:"本场已见",giftStatusOk:"正常",giftStatusWarn:"警告",giftStatusError:"更新失败",giftStatusUpdating:"更新中",giftStatusIdle:"未更新",giftLastSuccess:"最近成功更新",giftCacheCount:"缓存礼物数",giftRemoteCount:"本次远端解析",giftChanged:"名称变化",giftPreserved:"保留旧条目",giftRegion:"日本区链接",giftResolved:"ID已匹配",giftVerified:"已确认日语",giftPending:"待确认",giftUnresolved:"未匹配",giftRejected:"拒绝旧错误",giftRecovered:"安全补匹配",giftConflicts:"冲突已忽略",giftIdentityRejected:"身份不符拒绝",giftSortPriceDesc:"价格：高→低",giftSortPriceAsc:"价格：低→高",giftSortIdAsc:"ID：小→大",giftSortIdDesc:"ID：大→小",giftSortJa:"日语名",giftSortEn:"英文名",giftSortSeen:"本场已见优先",giftSortMissingJa:"缺少日语名优先",giftRows:"显示 {n} / {total}"},
en:{instance:"Instance",statusDetails:"Status",navDashboard:"Overview",navAll:"All",navComment:"Comments",navGift:"Gifts",navGiftCatalog:"Gift Catalog",navTreasure:"Treasure Boxes",navJoin:"Joins",navLike:"Likes",navShare:"Shares",navFollow:"Follows",navEmote:"Emotes",navUnknown:"Unknown",navTikTokSystem:"TikTok System",storageSettings:"Data Path",tiktokAuth:"Monitor Account",authTitle:"TikTok Monitor Account",authEnabled:"Monitor account signed in · authenticated WebSocket",authAccount:"Monitor account",authIdentityUnknown:"Identity not identified yet (login still works)",authShadow:"Anonymous data source",sourcePrimaryAuth:"Authenticated monitor",sourcePrimaryAnon:"Anonymous primary",sourceConnected:"Connected",sourceConnecting:"Connecting",sourceReconnecting:"Reconnecting",sourceStopped:"Stopped",sourceError:"Error",sourceDisabled:"Disabled",sourceUnavailable:"Unavailable this session",sourceWorkerRunning:"Worker running",sourceAccount:"Account",sourceHost:"Host",sourcePrimary:"Primary",sourceShadow:"Anonymous data source",sourceDirect:"Direct WSS · PirateTok",healthDirectMissing:"Direct WSS source is not running",healthDirectNotNormal:"Direct WSS source: {state}",authAnonymous:"No monitor account · anonymous WebSocket",authWhy:"Use a normal spare/private viewer account for monitoring, not the account that is broadcasting. It only needs to be able to watch the target LIVE normally.",authWarning:"After QR login, Collector reads only sessionid and tt-target-idc. sessionid is protected locally with Windows DPAPI. When the authenticated WebSocket starts, TikTokLive sends both credentials to api.eulerstream.com for signing.",authNeverShare:"No cookie hunting is needed. Never paste sessionid into chat, logs or screenshots. The QR browser uses a one-time temporary profile that is closed and deleted automatically after success.",authAck:"Continue with QR login? First switch the TikTok app on your phone to the ordinary spare/viewer account you want to use for monitoring. Its login credentials will later be sent to api.eulerstream.com to sign the authenticated WebSocket.",authQrStart:"QR Sign In Monitor Account",authQrCancel:"Cancel QR Login",authQrHint:"Collector opens TikTok's official QR login in Edge/Chrome. Scan and confirm on your phone; Collector finishes the rest automatically.",authQrLaunching:"Opening TikTok QR login…",authQrWaiting:"Waiting for scan and confirmation…",authQrSuccess:"QR login complete. The monitor account is saved; you can start collection now.",authQrError:"QR login failed",authAdvanced:"Advanced: manual cookies (normally unnecessary)",authSave:"Save Manually & Enable",authDisable:"Sign Out / Change Monitor Account",authBusy:"Stop collection before changing the monitor account.",authSessionPlaceholder:"sessionid",authStoredPlaceholder:"Stored encrypted; re-enter to replace",authReenter:"Re-enter sessionid to manually replace the stored authentication.",treasureWindow:"Projection Window",pageTikTokSystem:"TikTok System Messages",subTikTokSystem:"TikTok LIVE room-native notices, tips and banners; separate from Collector connection status.",storageTitle:"Data Storage",storageCurrent:"Current data folder",storageDefault:"Use Version Default",storageApply:"Save & Use",storageHint:"The default remains this version's internal data folder. Once changed, later versions under the same parent inherit it until you change it again.",storageBusy:"Stop collection before changing the data folder.",portal:"Portal",portalIncomplete:"Portal (cleanup only)",normalTreasure:"Treasure Box",totalSpend:"Treasure Amount",treasurePool:"Protocol Detail",treasureUnknown:"Unknown ⚠",treasureAmountStats:"{records} treasure records · {known} with amount · {unknown} amount unknown",promotionCoins:"Reach / Recipients",recipients:"Recipients",navIntegrity:"Integrity",navMember:"Member Display",multiNote:"Each process uses its own local port and instance ID.<br>Multiple copies/versions can run together.<br>The GUI is outside the TikTok receive path.",history:"History",historyReadOnly:"History · Read only",livePage:"Live page",start:"Start",stop:"Stop & Save",refresh:"Refresh",exitInstance:"Exit Instance",sumComments:"Comments",sumCommentUsers:"Commenters",sumGiftValue:"Gift Value",sumGiftUsers:"Gift Senders",sumLikes:"Total Likes",sumShare:"Shares",sumFollow:"Follows",sumTreasure:"Treasure Records",sumRate:"Events/min",clear:"Clear",collapseAll:"Collapse",exportView:"Export View",noData:"No data",searchPlaceholder:"Global filter: user / comment / gift / ID…",detail:"Details",userRank:"User Ranking",byUser:"By User",byGift:"By Gift",allRange:"All",min10:"Last 10m",min30:"Last 30m",showLikes:"Show Likes",hideLikes:"Hide Likes",unrecognized:"Unrecognized",details:"Details",autoLatest:"Following latest",autoPaused:"Auto-follow paused ({s}s)",newEvents:"{n} new · Latest",statusIdle:"Idle",statusStarting:"Connecting",statusRunning:"Collecting",statusReconnecting:"Reconnecting",statusRetryStarting:"Connection failed, retrying",initialWait:"Waiting {s}s",statusStopping:"Stopping",statusStoppingWait:"Ending current LIVE and preparing watcher",statusWaitingNext:"Waiting for next LIVE",statusStartingNext:"New LIVE detected, starting",statusEnded:"LIVE ended",statusStopped:"Stopped",statusError:"Error",reconnectAttempt:"attempt {n}",reconnectDowntime:"offline {s}s",pageDashboard:"Overview",subDashboard:"Current collection status",pageAll:"All Events",subAll:"Full event view; likes hidden by default",pageComment:"Comments",subComment:"Live comments and commenter ranking",pageGift:"Gifts",subGift:"Gift details and aggregated rankings",pageGiftCatalog:"Gift Catalog",subGiftCatalog:"Auto-updates at session start; manual refresh is available and old cache is preserved on errors.",pageTreasure:"Treasure Boxes",subTreasure:"Events sharing one TreasureBoxID are shown as one box; click to inspect the full event lifecycle without dropping underlying data.",pageJoin:"Joins",subJoin:"JoinEvent",pageLike:"Likes",subLike:"Like details and total-by-user ranking",pageShare:"Shares",pageFollow:"Follows",pageEmote:"Emotes",pageUnknown:"Unknown Events",pageIntegrity:"Integrity",subIntegrity:"All / Raw / Clean differences",time:"Time",type:"Type",user:"User",comment:"Comment",content:"Content / Gift",image:"Image",quantity:"Qty",unit:"Unit",totalValue:"Total Value",eventLikes:"3s Likes",tiktokTotal:"TikTok Total",giftCount:"Gift Qty",giftValue:"Gift Value",commentCount:"Comments",likeCount:"Likes",giftName:"Gift",treasureId:"Box ID",treasureDiamonds:"Diamonds",treasurePeople:"Recipients",treasureOpen:"Open At",treasureBiz:"Business Type",treasureCount:"Treasure Boxes",treasureEvents:"Events",treasureFirst:"First event",treasureLater:"Later event #{n}",treasureFullFields:"All fields",treasureObjectsEvents:"{boxes} boxes / {events} events",expand:"Click to expand",visible:"Showing {a} / {b}",pageCount:"{n} rows",session:"Session folder",guiRecent:"GUI keeps the latest {n} rows for detail views; complete files and session rankings remain intact.",processTitle:"Instance Status",healthNormal:"Normal",healthWarn:"Degraded",healthBad:"Error",healthNotFull:"System is not fully healthy",healthPrimaryNotNormal:"Primary route: {state}",healthShadowMissing:"Anonymous data source is not running",healthShadowNotNormal:"Anonymous data source: {state}",healthShadowRecovered:"Anonymous data source disconnected {n} time(s) this session and has recovered",healthPrimaryRecovered:"Primary route disconnected {n} time(s) this session and has recovered",healthAvailabilityOk:"Availability: primary collection is still running",healthAvailabilityRisk:"Availability: primary collection is affected",healthIntegrityFull:"Integrity: dual-route coverage is complete",healthIntegrityPartial:"Integrity: dual-route coverage is incomplete or degraded",healthClickDetails:"Click for detailed status",healthV3Current:"V3 multi-source integrity is not fully healthy",healthV3Historical:"This session had a source/integrity incident; the incident remains recorded",healthV3Coverage:"Cross-source strong-ID coverage {r}",healthV3Pipeline:"V3 pipeline error: {e}",healthProcessBad:"Process or storage error",healthProcessWarn:"High load or GUI backlog",pid:"PID",port:"Port",uptime:"Uptime",cpu:"CPU",memory:"Process Memory",memoryPct:"Process Memory %",systemMemory:"System Memory",threads:"Threads",diskRead:"Disk Read",diskWrite:"Disk Write",lastEvent:"Last Event",eventRate:"Events/min",lag:"GUI Backlog",files:"File Sizes",pin:"Pin User",unpin:"Unpin User",viewActivity:"View All Activity",userCard:"User Card",firstSeen:"First Seen",lastSeen:"Last Seen",giftTypes:"Gift Types",joins:"Joins",shares:"Shares",follows:"Follows",close:"Close",exitConfirm:"Exit this Collector instance?\nOther open versions/instances will not be affected.",exited:"This instance has exited. Other Collector instances are unaffected; you may close this tab.",guiError:"GUI read error",exportEmpty:"There is no table content to export.",giftUpdateNow:"Update Now",giftCatalogSearch:"Filter: Japanese / English / ID",giftSource:"Source",giftObserved:"Seen",giftStatusOk:"OK",giftStatusWarn:"Warning",giftStatusError:"Update failed",giftStatusUpdating:"Updating",giftStatusIdle:"Not updated",giftLastSuccess:"Last successful update",giftCacheCount:"Cached gifts",giftRemoteCount:"Remote parsed",giftChanged:"Renamed",giftPreserved:"Old entries preserved",giftRegion:"Japan-region links",giftResolved:"IDs resolved",giftVerified:"Japanese verified",giftPending:"Pending verification",giftUnresolved:"Unresolved",giftRejected:"Bad legacy rejected",giftRecovered:"Safely recovered",giftConflicts:"Conflicts ignored",giftIdentityRejected:"Identity rejected",giftSortPriceDesc:"Price: high→low",giftSortPriceAsc:"Price: low→high",giftSortIdAsc:"ID: low→high",giftSortIdDesc:"ID: high→low",giftSortJa:"Japanese name",giftSortEn:"English name",giftSortSeen:"Seen this live first",giftSortMissingJa:"Missing Japanese first",giftRows:"Showing {n} / {total}"},
ja:{instance:"インスタンス",statusDetails:"状態詳細",navDashboard:"概要",navAll:"すべて",navComment:"コメント",navGift:"ギフト",navGiftCatalog:"ギフト一覧",navTreasure:"宝箱",navJoin:"入室",navLike:"いいね",navShare:"シェア",navFollow:"フォロー",navEmote:"専用スタンプ",navUnknown:"未識別",navTikTokSystem:"TikTokシステム",storageSettings:"データ保存先",tiktokAuth:"監視アカウント",authTitle:"TikTok監視アカウント",authEnabled:"監視アカウントでログイン済み · 認証WebSocket",authAccount:"監視アカウント",authIdentityUnknown:"アカウント識別未完了（ログインには影響しません）",authShadow:"匿名データ回線",sourcePrimaryAuth:"ログイン監視回線",sourcePrimaryAnon:"匿名メイン回線",sourceConnected:"接続済み",sourceConnecting:"接続中",sourceReconnecting:"再接続中",sourceStopped:"停止済み",sourceError:"異常",sourceDisabled:"無効",sourceUnavailable:"このセッションでは利用不可",sourceWorkerRunning:"プロセス正常",sourceAccount:"アカウント",sourceHost:"Host",sourcePrimary:"メイン回線",sourceShadow:"匿名データ回線",sourceDirect:"ダイレクトWSS · PirateTok",healthDirectMissing:"ダイレクトWSS回線が起動していません",healthDirectNotNormal:"ダイレクトWSS回線：{state}",authAnonymous:"監視アカウント未ログイン · 匿名WebSocket",authWhy:"配信中のアカウントではなく、通常の予備/個人視聴アカウントを監視用に使うことを推奨します。対象LIVEを普通に視聴できれば十分です。",authWarning:"QRログイン後、Collectorが取得するのはsessionidとtt-target-idcだけです。sessionidはWindows DPAPIで暗号化保存します。認証WebSocket開始時、TikTokLiveは署名のため両方をapi.eulerstream.comへ送信します。",authNeverShare:"Cookieを手動で探す必要はありません。sessionidをチャット・ログ・スクリーンショットへ貼らないでください。QRブラウザは一時プロファイルを使い、成功後に自動終了・削除します。",authAck:"QRログインを続けますか？先にスマホのTikTokを、監視に使う通常の予備/個人アカウントへ切り替えてください。ログイン資格情報は後で認証WebSocket署名のためapi.eulerstream.comへ送信されます。",authQrStart:"QRで監視アカウントにログイン",authQrCancel:"QRログインをキャンセル",authQrHint:"Edge/ChromeでTikTok公式QRログインを自動で開きます。スマホでスキャンして確認すれば、残りは自動です。",authQrLaunching:"TikTok QRログインを開いています…",authQrWaiting:"スキャンと確認を待っています…",authQrSuccess:"QRログイン完了。監視アカウントを保存しました。すぐ収集開始できます。",authQrError:"QRログイン失敗",authAdvanced:"詳細：Cookieを手動入力（通常不要）",authSave:"手動保存して有効化",authDisable:"ログアウト / 監視アカウント変更",authBusy:"収集中は監視アカウントを変更できません。停止して保存してください。",authSessionPlaceholder:"sessionid",authStoredPlaceholder:"暗号化保存済み。変更時は再入力",authReenter:"保存済み認証を手動変更するにはsessionidを再入力してください。",treasureWindow:"投影ウィンドウ",pageTikTokSystem:"TikTokシステムメッセージ",subTikTokSystem:"TikTok LIVEルーム由来の通知・ヒント・バナー。Collector自身の接続状態とは分離します。",storageTitle:"データ保存先",storageCurrent:"現在のデータフォルダ",storageDefault:"バージョン内の既定値へ",storageApply:"保存して使用",storageHint:"初期値はこのバージョン内のdataです。一度変更すると、同じ親フォルダの後続バージョンにも継承され、再変更するまで維持されます。",storageBusy:"収集中はデータ保存先を変更できません。停止して保存してください。",portal:"Portal",portalIncomplete:"Portal（終了イベントのみ）",normalTreasure:"宝箱",totalSpend:"宝箱金額",treasurePool:"プロトコル詳細",treasureUnknown:"不明 ⚠",treasureAmountStats:"宝箱記録 {records} · 金額あり {known} · 金額不明 {unknown}",promotionCoins:"リーチ / 受取",recipients:"受取人数",navIntegrity:"完全性",navMember:"メンバー画面",multiNote:"各プロセスは独立したローカルポートとIDを使用します。<br>同一/異なるバージョンを同時起動できます。<br>GUIはTikTok受信経路に入りません。",history:"履歴",historyReadOnly:"履歴データ · 読み取り専用",livePage:"リアルタイム",start:"収集開始",stop:"停止して保存",refresh:"更新",exitInstance:"このインスタンスを終了",sumComments:"コメント数",sumCommentUsers:"コメントユーザー",sumGiftValue:"ギフト総額",sumGiftUsers:"ギフト送信者",sumLikes:"いいね総数",sumShare:"シェア",sumFollow:"フォロー",sumTreasure:"宝箱記録",sumRate:"イベント/分",clear:"クリア",collapseAll:"すべて閉じる",exportView:"現在の表示を出力",noData:"データなし",searchPlaceholder:"全体フィルター：ユーザー / コメント / ギフト / ID…",detail:"明細",userRank:"ユーザー順位",byUser:"ユーザー別",byGift:"ギフト別",allRange:"全期間",min10:"直近10分",min30:"直近30分",showLikes:"いいねを表示",hideLikes:"いいねを非表示",unrecognized:"未識別",details:"詳細",autoLatest:"最新を自動追従",autoPaused:"自動追従を一時停止（{s}秒）",newEvents:"新着 {n} · 最新へ",statusIdle:"未開始",statusStarting:"接続中",statusRunning:"収集中",statusReconnecting:"再接続中",statusRetryStarting:"未接続・再試行中",initialWait:"待機 {s} 秒",statusStopping:"停止中",statusStoppingWait:"今回を終了して次のLIVE待機を準備中",statusWaitingNext:"次のLIVEを待機中",statusEnded:"このLIVEは終了",statusStartingNext:"新しいLIVEを検出・起動中",statusStopped:"停止済み",statusError:"エラー",reconnectAttempt:"{n} 回目",reconnectDowntime:"切断 {s} 秒",pageDashboard:"概要",subDashboard:"現在のLIVE収集状態",pageAll:"全イベント",subAll:"完全イベント表示。いいねは初期状態で非表示",pageComment:"コメント",subComment:"コメント明細とユーザー別順位",pageGift:"ギフト",subGift:"ギフト明細・ユーザー別・ギフト別集計",pageGiftCatalog:"ギフト一覧",subGiftCatalog:"収集開始時に自動更新。手動更新も可能で、異常時は前回の成功キャッシュを保持します。",pageTreasure:"宝箱",subTreasure:"同じ TreasureBoxID のイベントを1つの宝箱として表示し、クリックすると元イベントをすべて確認できます。",pageJoin:"入室",subJoin:"JoinEvent",pageLike:"いいね",subLike:"いいね明細とユーザー別総数順位",pageShare:"シェア",pageFollow:"フォロー",pageEmote:"専用スタンプ",pageUnknown:"未識別イベント",pageIntegrity:"完全性",subIntegrity:"All / Raw / Clean の差分",time:"時刻",type:"種類",user:"ユーザー",comment:"コメント",content:"内容 / ギフト",image:"画像",quantity:"数量",unit:"単価",totalValue:"総額",eventLikes:"3秒いいね",tiktokTotal:"TikTok累計",giftCount:"ギフト総数",giftValue:"ギフト総額",commentCount:"コメント数",likeCount:"いいね総数",giftName:"ギフト",treasureId:"宝箱ID",treasureDiamonds:"ダイヤ数",treasurePeople:"受取人数",treasureOpen:"開封時刻",treasureBiz:"業務タイプ",treasureCount:"宝箱数",treasureEvents:"イベント数",treasureFirst:"最初のイベント",treasureLater:"後続イベント #{n}",treasureFullFields:"全フィールド",treasureObjectsEvents:"宝箱 {boxes} / イベント {events}",expand:"クリックで展開",visible:"表示 {a} / {b}",pageCount:"{n} 件",session:"セッションフォルダ",guiRecent:"明細表示は最新 {n} 件を保持します。完全履歴とセッション集計は維持されます。",processTitle:"現在のインスタンス状態",healthNormal:"正常",healthWarn:"縮退",healthBad:"異常",healthNotFull:"現在は完全正常状態ではありません",healthPrimaryNotNormal:"メイン回線：{state}",healthShadowMissing:"匿名データ回線が起動していません",healthShadowNotNormal:"匿名データ回線：{state}",healthShadowRecovered:"匿名データ回線はこのセッションで {n} 回切断し、現在は復旧済み",healthPrimaryRecovered:"メイン回線はこのセッションで {n} 回切断し、現在は復旧済み",healthAvailabilityOk:"可用性：メイン回線は収集中",healthAvailabilityRisk:"可用性：メイン収集に影響あり",healthIntegrityFull:"完全性：2回線とも完全",healthIntegrityPartial:"完全性：2回線データは不完全または縮退履歴あり",healthClickDetails:"クリックして詳細を確認",healthV3Current:"V3 マルチソース整合性が完全正常ではありません",healthV3Historical:"このセッションでデータソース/整合性異常が発生し、記録を保持しています",healthV3Coverage:"二重ソース強IDカバレッジ {r}",healthV3Pipeline:"V3 パイプライン異常：{e}",healthProcessBad:"プロセスまたは保存異常",healthProcessWarn:"高負荷またはGUI遅延",pid:"PID",port:"ポート",uptime:"稼働時間",cpu:"CPU",memory:"プロセスメモリ",memoryPct:"プロセスメモリ比率",systemMemory:"PC全体メモリ",threads:"スレッド数",diskRead:"ディスク読込",diskWrite:"ディスク書込",lastEvent:"最新イベント",eventRate:"イベント/分",lag:"GUI読込遅延",files:"ファイルサイズ",pin:"このユーザーを注目",unpin:"注目解除",viewActivity:"このユーザーの全活動を見る",userCard:"ユーザーカード",firstSeen:"初回",lastSeen:"最終",giftTypes:"ギフト種類",joins:"入室",shares:"シェア",follows:"フォロー",close:"閉じる",exitConfirm:"このCollectorインスタンスを終了しますか？\n他のバージョン/インスタンスには影響しません。",exited:"このインスタンスは終了しました。他のCollectorには影響しません。このタブを閉じられます。",guiError:"GUI読込エラー",exportEmpty:"出力できる表データがありません。",giftUpdateNow:"今すぐ更新",giftCatalogSearch:"絞り込み：日本語 / English / ID",giftSource:"出典",giftObserved:"配信で確認",giftStatusOk:"正常",giftStatusWarn:"警告",giftStatusError:"更新失敗",giftStatusUpdating:"更新中",giftStatusIdle:"未更新",giftLastSuccess:"最終成功更新",giftCacheCount:"キャッシュ件数",giftRemoteCount:"今回取得",giftChanged:"名称変更",giftPreserved:"旧データ保持",giftRegion:"日本地域リンク",giftResolved:"ID照合済み",giftVerified:"日本語確認済み",giftPending:"確認待ち",giftUnresolved:"未照合",giftRejected:"旧誤データ除外",giftRecovered:"安全再照合",giftConflicts:"競合を無視",giftIdentityRejected:"不一致拒否",giftSortPriceDesc:"価格：高→低",giftSortPriceAsc:"価格：低→高",giftSortIdAsc:"ID：小→大",giftSortIdDesc:"ID：大→小",giftSortJa:"日本語名",giftSortEn:"英語名",giftSortSeen:"配信で確認済み優先",giftSortMissingJa:"日本語名なし優先",giftRows:"表示 {n} / {total}"}}
I18N.zh.reportCenter='报告中心';I18N.ja.reportCenter='レポートセンター';I18N.en.reportCenter='Report Center';
let lang=localStorage.getItem('tlc_lang')||'zh'; if(!I18N[lang])lang='zh';
const historyParams=new URLSearchParams(location.search),historyId=historyParams.get('history')||'',historyMode=!!historyId;
function tr(k,v={}){let s=(I18N[lang]&&I18N[lang][k])||I18N.zh[k]||k;for(const [a,b] of Object.entries(v))s=s.replaceAll('{'+a+'}',b);return s}
let currentPage='dashboard',subview={comment:'detail',gift:'detail',like:'detail'},rankRange='all';let timedGiftData=null,timedGiftSort='time',lastTimedGiftAt=0;
let lastUserScrollAt=0,lastTableScrollTop=0,latestData=null,analyticsData=null,analyticsTimer=0,lastAnalyticsAt=0;let lastTableSignature='',lastPageTotal=0,pendingCount=0,searchTerm='',searchTimer=null,expandedKey='',expandedGiftUserKey='';let lastExportRecords=[],lastExportMode='detail';const HOLD_MS=30000;
let showLikesAll=localStorage.getItem('tlc_all_show_likes')==='1';let pinned=new Set(JSON.parse(localStorage.getItem('tlc_pinned_users')||'[]'));
function esc(x){return String(x??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]))}
function pick(o,...ks){for(const k of ks){if(o&&o[k]!==undefined&&o[k]!==null&&o[k]!=='')return o[k]}return''}
function stOf(r){return (r&&typeof r.structured==='object'&&r.structured)||r||{}}function semanticKindOf(r){if(r&&r.kind==='emote_chat')return'emote_chat';const s=stOf(r);return String(pick(s,'type')||pick(r,'kind','type')||'unknown')}function kindOf(r){const k=semanticKindOf(r);return(k==='envelope'||k==='portal_result')?'treasure_box':k}
function userObj(r){return pick(stOf(r),'user')||pick(r,'user')||{}}function userOf(r){const u=userObj(r);return pick(u,'nickname','display_id','unique_id')||'—'}function userKey(r){const u=userObj(r);return String(pick(u,'user_id','id','unique_id','display_id','nickname')||'')}function userLevel(r){return pick(userObj(r),'user_level')}
function userIds(r){const u=userObj(r);return [pick(u,'nickname'),pick(u,'display_id'),pick(u,'unique_id'),pick(u,'user_id','id')].filter(Boolean).join(' ')}
function formatJST(value,full=true){
 if(value===null||value===undefined||value==='')return '—';
 let d;
 if(typeof value==='number'){d=new Date(value>1e12?value:value*1000)}
 else {const v=String(value).trim();d=new Date(v)}
 if(!Number.isFinite(d.getTime()))return String(value).replace('T',' ').replace(/(?:Z|[+-]\d\d:\d\d)$/,'').slice(0,19);
 return new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Tokyo',year:full?'numeric':undefined,
   month:full?'2-digit':undefined,day:full?'2-digit':undefined,hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(d).replace(' ',' ');
}
function humanizeDisplayedTimes(obj){
 const recur=(v,key='')=>{
   if(Array.isArray(v))return v.map(x=>recur(x));
   if(v&&typeof v==='object'){const out={};for(const [k,x] of Object.entries(v))out[k]=recur(x,k);return out;}
   if(typeof v==='string'&&/(?:^time$|^timestamp$|^last_seen$|^first_seen$|^captured_at$|_at$|^last_scan$|^event_time$)/.test(key)&&/^\d{4}-\d{2}-\d{2}T/.test(v))return formatJST(v);
   return v;
 };return recur(obj);
}
function timeOf(r){const t=pick(r,'captured_at','time','timestamp')||pick(stOf(r),'captured_at')||'';return formatJST(t,false)}function stampMs(r){const t=pick(r,'captured_at','time','timestamp')||'';const n=Date.parse(t);return Number.isFinite(n)?n:0}
function msgIdOf(r){return String(pick(r,'msg_id')||pick(stOf(r),'msg_id')||'')}function recordKey(r,i){return msgIdOf(r)||[timeOf(r),kindOf(r),userOf(r),i].join('|')}
function giftOf(r){return pick(stOf(r),'gift')||pick(r,'gift')||{}}function treasureOf(r){const s=stOf(r);return pick(s,'envelope')||pick(s,'treasure_box')||pick(r,'envelope')||pick(r,'treasure_box')||{}}function portalResultOf(r){return pick(stOf(r),'portal_result')||pick(r,'portal_result')||{}}function giftNameEN(g){return pick(g,'name_en','name','gift_name')||'Gift'}function giftNameJP(g){return pick(g,'_display_name_ja','name_ja','ja_name','japanese_name','localized_name')||''}function imageUrl(g){let u=pick(g,'image_url','icon_url');if(u)return u;const a=pick(g,'image_urls');return Array.isArray(a)&&a.length?a[0]:''}
function qtyOf(r){const g=giftOf(r);return pick(g,'quantity','repeat_count')||pick(stOf(r),'quantity','repeat_count')||1}function unitOf(r){const g=giftOf(r);return pick(g,'diamond_count','unit_value')||pick(stOf(r),'diamond_count')||''}function totalOf(r){const q=Number(qtyOf(r)),u=Number(unitOf(r));return Number.isFinite(q)&&Number.isFinite(u)&&u!==0?q*u:''}
function emotesOf(r){const s=stOf(r),e=pick(s,'emotes')||pick(r,'emotes')||[];return Array.isArray(e)?e:[]}function emoteLabels(e){return (e||[]).map(x=>pick(x,'name','display_name')||('EMOTE_ID='+pick(x,'emote_id','id'))).filter(Boolean)}function emoteText(r){const e=emotesOf(r),labels=emoteLabels(e);return labels.length?'（识别为：'+labels.join('、')+'）':'（未取得名称/ID）'}function rawCommentText(r){const s=stOf(r),t=pick(s,'message','content')||pick(r,'message','content')||'',e=emotesOf(r);return (t+(e.length?' '+emoteText(r):'')).trim()||'（空文本；Raw 已保存）'}
function isPureEmote(r){const s=stOf(r),t=String(pick(s,'message','content')||'').trim(),e=emotesOf(r);const markerOnly=t&&/^[\uFFFC\uFFFD\s]+$/.test(t);return (!t&&e.length>0)||markerOnly||Boolean(s.unrecognized_emote)}
function emoteImageUrl(e){let u=pick(e,'image_url');if(u)return u;const a=pick(e,'image_urls');return Array.isArray(a)&&a.length?a[0]:''}
function emoteHtml(r){const es=emotesOf(r);if(!es.length)return `<span class="muted">${esc(emoteText(r))}</span>`;return `<div class="emotewrap">${es.map(e=>{const u=emoteImageUrl(e),id=pick(e,'emote_id','id')||'EMOTE';return u?`<img class="emoteimg" src="${esc(u)}" loading="lazy" title="${esc(id)}" onerror="this.outerHTML='<span class=&quot;emotefallback&quot;>EMOTE</span>'">`:`<span class="emotefallback">${esc(id)}</span>`}).join('')}</div>`}
function typeLabel(k){const m={comment:'navComment',gift:'navGift',treasure_box:'navTreasure',join:'navJoin',like:'navLike',share:'navShare',follow:'navFollow',emote_chat:'navComment',tt_system:'navTikTokSystem',unknown:'navUnknown'};return tr(m[k]||k)}function typeHtml(k){return `<span class="typepill t-${esc(k)}">${esc(typeLabel(k))}</span>`}
function pageMeta(){const m={dashboard:['pageDashboard','subDashboard'],all:['pageAll','subAll'],comment:['pageComment','subComment'],gift:['pageGift','subGift'],treasure_box:['pageTreasure','subTreasure'],join:['pageJoin','subJoin'],like:['pageLike','subLike'],share:['pageShare',''],follow:['pageFollow',''],emote_chat:['pageEmote',''],tt_system:['pageTikTokSystem','subTikTokSystem'],unknown:['pageUnknown',''],gift_catalog:['pageGiftCatalog','subGiftCatalog'],integrity:['pageIntegrity','subIntegrity'],member:['navMember','']};const x=m[currentPage]||[currentPage,''];return[tr(x[0]),x[1]?tr(x[1]):'']}
function applyLanguage(){document.documentElement.lang=lang==='zh'?'zh-CN':lang==='ja'?'ja':'en';document.querySelectorAll('[data-i18n]').forEach(e=>e.textContent=tr(e.dataset.i18n));document.querySelectorAll('[data-i18n-html]').forEach(e=>e.innerHTML=tr(e.dataset.i18nHtml));document.querySelectorAll('[data-i18n-placeholder]').forEach(e=>e.placeholder=tr(e.dataset.i18nPlaceholder));document.querySelectorAll('.langswitch button').forEach(b=>b.classList.toggle('active',b.dataset.lang===lang));document.getElementById('searchBox').placeholder=tr('searchPlaceholder');document.getElementById('target').placeholder='@username / TikTok LIVE URL';updatePageHead();memberLocalize();buildSubtabs();updateAllLikesButton();if(latestData)render(latestData,true)}
function setLang(x){const el=document.getElementById('tablePage'),y=el.scrollTop;lang=x;localStorage.setItem('tlc_lang',lang);applyLanguage();const audience=document.querySelector('[data-i18n=audience]');if(audience)audience.textContent=({zh:'用户总览',ja:'視聴者一覧',en:'Audience'})[lang]||'用户总览';if(!isFollowView()||userRecentlyScrolled())setTableScrollTop(el,y)}
function updatePageHead(){const m=pageMeta();document.getElementById('pageTitle').textContent=m[0];document.getElementById('pageSub').textContent=m[1]}
function buildSubtabs(){const box=document.getElementById('subtabs');box.innerHTML='';let tabs=[];if(currentPage==='comment')tabs=[['detail','detail'],['users','userRank']];if(currentPage==='gift')tabs=[['detail','detail'],['users','byUser'],['gifts','byGift'],['timed','定时统计']];if(currentPage==='like')tabs=[['detail','detail'],['users','userRank']];for(const [id,key] of tabs){const b=document.createElement('button');b.textContent=tr(key);b.classList.toggle('active',(subview[currentPage]||'detail')===id);b.onclick=()=>setSubview(id);box.appendChild(b)}box.classList.toggle('hidden',tabs.length===0);const rank=isRankView();document.getElementById('rangeTabs').classList.toggle('hidden',!rank);document.querySelectorAll('#rangeTabs button').forEach(b=>{b.textContent=b.dataset.range==='all'?tr('allRange'):b.dataset.range==='10'?tr('min10'):tr('min30');b.classList.toggle('active',b.dataset.range===rankRange)});document.getElementById('collapseBtn').classList.toggle('hidden',!rank||!expandedKey)}
function isRankView(){return (currentPage==='comment'&&subview.comment==='users')||(currentPage==='gift'&&subview.gift!=='detail')||(currentPage==='like'&&subview.like==='users')}
function setSubview(v){subview[currentPage]=v;expandedKey='';expandedGiftUserKey='';analyticsData=null;lastTableSignature='';buildSubtabs();if(isRankView())refreshAnalytics(true);if(isTimedGiftView())refreshTimedGifts(true);if(latestData)render(latestData,true)}
function isTimedGiftView(){return currentPage==='gift'&&subview.gift==='timed'}function setRange(v){rankRange=v;expandedKey='';expandedGiftUserKey='';analyticsData=null;document.querySelectorAll('#rangeTabs button').forEach(b=>b.classList.toggle('active',b.dataset.range===v));refreshAnalytics(true)}function collapseAll(){expandedKey='';expandedGiftUserKey='';buildSubtabs();if(latestData)render(latestData,true)}
function setPage(p){stopFollowAnimation();renderedEventView='';currentPage=p;expandedKey='';expandedGiftUserKey='';lastTableSignature='';lastPageTotal=0;pendingCount=0;lastUserScrollAt=0;document.querySelectorAll('#nav button').forEach(b=>b.classList.toggle('active',b.dataset.page===p));document.getElementById('dashboard').classList.toggle('hidden',p!=='dashboard');const tableMode=!['dashboard','integrity','gift_catalog','member'].includes(p);document.getElementById('tablePage').classList.toggle('hidden',!tableMode);document.getElementById('tableTools').classList.toggle('hidden',!tableMode);document.getElementById('integrityPage').classList.toggle('hidden',p!=='integrity');document.getElementById('giftCatalogPage').classList.toggle('hidden',p!=='gift_catalog');document.getElementById('memberPage').classList.toggle('hidden',p!=='member');if(p==='member'){if(!memberSettingsLoaded)loadMemberSettings();pollMemberHistory();}updatePageHead();buildSubtabs();updateAllLikesButton();const tw=document.getElementById('treasureWindowBtn');if(tw)tw.classList.toggle('hidden',p!=='treasure_box'||historyMode);if(p==='gift_catalog')refreshGiftCatalog();document.getElementById('timedGiftBar').classList.toggle('hidden',!isTimedGiftView());if(isRankView())refreshAnalytics(true);if(isTimedGiftView())refreshTimedGifts(true);if(latestData)render(latestData,true);updateFollowState()}
function clearSearch(){document.getElementById('searchBox').value='';searchTerm='';lastTableSignature='';if(latestData)render(latestData,true)}document.getElementById('searchBox').addEventListener('input',e=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{searchTerm=e.target.value.trim().toLowerCase();lastTableSignature='';if(latestData)render(latestData,true)},100)});
function toggleAllLikes(){showLikesAll=!showLikesAll;localStorage.setItem('tlc_all_show_likes',showLikesAll?'1':'0');lastTableSignature='';updateAllLikesButton();if(latestData)render(latestData,true)}function updateAllLikesButton(){const b=document.getElementById('toggleLikesBtn');b.classList.toggle('hidden',currentPage!=='all');b.textContent=showLikesAll?tr('hideLikes'):tr('showLikes')}
function matchesPage(k){if(currentPage==='all')return showLikesAll||k!=='like';if(currentPage==='comment')return k==='comment'||k==='emote_chat';return k===currentPage}function searchable(r){const s=stOf(r),g=giftOf(r);const b=treasureOf(r);return[kindOf(r),typeLabel(kindOf(r)),userIds(r),rawCommentText(r),giftNameEN(g),giftNameJP(g),pick(g,'gift_id','id'),pick(b,'envelope_id'),pick(b,'diamond_count'),pick(b,'people_count'),pick(b,'business_type'),msgIdOf(r)].join(' ').toLowerCase()}function pageBase(records){return records.filter(r=>matchesPage(kindOf(r)))}function pageFiltered(records){let base=pageBase(records);if(currentPage==='like'&&subview.like==='detail')base=groupLikes(base);if(!searchTerm)return base;return base.filter(r=>r._likeGroup?String(r._search||'').includes(searchTerm):searchable(r).includes(searchTerm))}
function groupLikes(rows){const m=new Map();for(const r of rows){const ms=stampMs(r)||0,b=Math.floor(ms/3000),uk=userKey(r),key=uk+'|'+b,s=stOf(r),cnt=Number(pick(s,'count','like_count')||0);let x=m.get(key);if(!x){x={_likeGroup:true,_key:key,_time:timeOf(r),_user:userOf(r),_userKey:uk,_level:userLevel(r),_count:0,_total:pick(s,'total','total_like_count')||'',_search:(userIds(r)+' '+userOf(r)).toLowerCase()};m.set(key,x)}x._count+=cnt;x._total=pick(s,'total','total_like_count')||x._total;x._time=timeOf(r)}return [...m.values()]}
function giftImageHtml(g){const url=g.image||imageUrl(g);return url?`<img class="giftimg" src="${esc(url)}" loading="lazy" onerror="this.outerHTML='<span class=&quot;placeholder&quot;>🎁</span>'">`:`<span class="placeholder">🎁</span>`}
function levelHtml(level){return level!==''&&level!==null&&level!==undefined?`<span class="leveltag">Lv${esc(level)}</span>`:''}function userHtmlBy(key,name,level){const mark=pinned.has(String(key))?'<span class="pinmark">★</span>':'';return `<div class="user">${mark}<span class="userlink" data-userkey="${esc(key)}" data-avatar-uid="${esc(key)}">${esc(name||'—')}</span>${levelHtml(level)}</div>`}function userHtml(r){return userHtmlBy(userKey(r),userOf(r),userLevel(r))}
function commentCell(r,allowFold=true){if(isPureEmote(r)&&emotesOf(r).length)return emoteHtml(r);const s=stOf(r),t=String(pick(s,'message','content')||'').trim();if(emotesOf(r).length)return `<div class="msg">${esc(t)}</div>${emoteHtml(r)}`;return `<div class="msg">${esc(rawCommentText(r))}</div>`}
function moderationCell(r){const m=(r&&r._moderation)||{};if(!m.flagged)return '—';const high=m.level==='high',label=high?'🔴 HIGH':'🟠 CHECK',bits=[];if((m.labels||[]).length)bits.push('labels: '+m.labels.join(', '));if((m.sources||[]).length)bits.push('sources: '+m.sources.join(', '));if((m.matches||[]).length)bits.push('matches: '+m.matches.join(', '));if((m.reasons||[]).length)bits.push('rules: '+m.reasons.join(', '));if(m.translation)bits.push('translation: '+m.translation);return `<span class="riskpill ${high?'risk-high':'risk-medium'}" title="${esc(bits.join(' | '))}">${label}</span>`}
function epochTime(v){const n=Number(v);if(!Number.isFinite(n)||n<=0)return'—';const ms=n>1e12?n:n*1000;const d=new Date(ms);if(Number.isNaN(d.getTime()))return String(v);return formatJST(ms,false)}
function meaningful(v){return v!==null&&v!==undefined&&v!==''&&v!==0&&v!=='0'}
function treasureGroupRows(records){const m=new Map();for(let idx=0;idx<records.length;idx++){const r=records[idx];if(kindOf(r)!=='treasure_box')continue;const b=treasureOf(r),id=String(pick(b,'envelope_id')||''),key=id||('__noid__'+recordKey(r,idx));let g=m.get(key);if(!g){g={_treasureGroup:true,key,id,first_time:timeOf(r),last_time:timeOf(r),user:'',user_key:'',level:null,diamonds:null,people:null,total:null,pool:null,promotion:null,recipients:null,unpack:null,biz:null,sourceGap:false,hasComplete:false,events:[]};m.set(key,g)}g.events.push(r);g.last_time=timeOf(r)||g.last_time;const sender=String(pick(b,'sender_name')||userOf(r)||'').trim();if(!g.user&&sender&&sender!=='—')g.user=sender;const uk=userKey(r)||String(pick(b,'sender_user_id')||'');if(!g.user_key&&uk)g.user_key=uk;if(g.level===null||g.level===undefined)g.level=userLevel(r);const dia=pick(b,'diamond_count'),people=pick(b,'people_count'),total=pick(b,'total_spend_coins'),pool=pick(b,'treasure_pool_coins'),promotion=pick(b,'promotion_coins'),recipients=pick(b,'recipient_count'),unpack=pick(b,'unpack_at'),biz=pick(b,'business_type');if(!meaningful(g.diamonds)&&meaningful(dia))g.diamonds=dia;if(!meaningful(g.people)&&meaningful(people))g.people=people;if(!meaningful(g.total)&&meaningful(total))g.total=total;if(!meaningful(g.pool)&&meaningful(pool))g.pool=pool;if(!meaningful(g.promotion)&&meaningful(promotion))g.promotion=promotion;if(!meaningful(g.recipients)&&meaningful(recipients))g.recipients=recipients;if(!meaningful(g.unpack)&&meaningful(unpack))g.unpack=unpack;if((g.biz===null||g.biz===undefined||g.biz==='')&&biz!==null&&biz!==undefined&&biz!=='')g.biz=biz;g.sourceGap=g.sourceGap||Boolean(pick(b,'source_gap'));g.hasComplete=g.hasComplete||pick(b,'complete')===true}return [...m.values()]}
function treasureGroupSearch(g){if(!searchTerm)return true;let text=[g.id,g.user,g.user_key,g.diamonds,g.people,g.unpack,g.biz].join(' ');for(const r of g.events)text+=' '+searchable(r);return text.toLowerCase().includes(searchTerm)}
function treasureRawJson(b){try{return JSON.stringify(b||{},null,2)}catch(_){return String(b||'')}}
function treasureEventHtml(r,i){const b=treasureOf(r),label=i===0?tr('treasureFirst'):tr('treasureLater',{n:i}),sender=pick(b,'sender_name')||userOf(r)||'—',unpack=pick(b,'unpack_at'),methods=pick(b,'protocol_methods'),hints=pick(b,'protocol_hints');return `<div class="nestedline" style="display:block;padding:10px 0"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><b>${esc(shortTime(timeOf(r)))}</b><span class="typepill">${esc(label)}</span><span>${esc(sender)}</span><span>💎 ${esc(pick(b,'diamond_count')??'—')}</span><span>👥 ${esc(pick(b,'people_count')??'—')}</span><span>${esc(tr('treasureOpen'))}: ${esc(epochTime(unpack))}</span><span>${esc(tr('treasureBiz'))}: ${esc(pick(b,'business_type')??'—')}</span></div><div class="muted" style="margin-top:5px;white-space:normal">ID ${esc(pick(b,'envelope_id')||'—')} · unpack_raw ${esc(unpack??'—')} · create_at ${esc(pick(b,'create_at')??'—')} · display ${esc(typeof pick(b,'display')==='object'?JSON.stringify(pick(b,'display')):(pick(b,'display')??'—'))} · MsgID ${esc(msgIdOf(r)||'—')} · class ${esc(pick(b,'event_class')||pick(r,'raw_event_class')||'—')} · method ${esc(pick(b,'common_method')||'—')}</div>${Array.isArray(methods)&&methods.length?`<div class="muted" style="margin-top:4px;white-space:normal">methods: ${esc(methods.join(', '))}</div>`:''}${hints&&typeof hints==='object'&&Object.keys(hints).length?`<div class="muted" style="margin-top:4px;white-space:normal">hints: ${esc(JSON.stringify(hints))}</div>`:''}<details style="margin-top:7px"><summary style="cursor:pointer">${esc(tr('treasureFullFields'))}</summary><pre style="white-space:pre-wrap;word-break:break-word;background:#11161c;border:1px solid #303844;border-radius:6px;padding:9px;margin:7px 0 0">${esc(treasureRawJson(b))}</pre></details></div>`}
function treasureGroupRows(records){const m=new Map();for(let i=0;i<records.length;i++){const r=records[i];if(kindOf(r)!=='treasure_box')continue;const b=treasureOf(r),id=String(pick(b,'envelope_id')||''),key=id||('__noid__'+recordKey(r,i));let g=m.get(key);if(!g){g={_treasureGroup:true,key,id,first_time:timeOf(r),user:'',user_key:'',people:null,biz:null,business_kind:'',amounts:new Set(),legacyAmounts:new Set(),sources:new Set(),legacySources:new Set(),events:[],conflict:false}}g.events.push(r);g.user|| (g.user=String(pick(b,'sender_name')||userOf(r)||''));g.user_key|| (g.user_key=userKey(r));const bt=pick(b,'business_type');if((g.biz===null||g.biz===undefined||g.biz==='')&&bt!==null&&bt!==undefined&&bt!=='')g.biz=bt;if(!g.business_kind)g.business_kind=String(pick(b,'business_kind')||'');const fd=pick(b,'_forensics');if(fd&&typeof fd==='object'){g.forensics=fd;const latest=fd.latest||{},mc=Number(latest.target_1000_candidate_count||0),pc=Array.isArray(fd.piratetok_temporal_1000_candidates)?fd.piratetok_temporal_1000_candidates.length:0;g.candidate1000=Math.max(Number(g.candidate1000||0),mc+pc)}const a=Number(b.diamond_count)>0?b.diamond_count:b.treasure_pool_coins;if(Number(a)>0){g.amounts.add(String(a));const src=pick(b,'amount_source')||pick(r,'source');if(src)g.sources.add(String(src));}for(const c of (b.amount_candidates||[])){if(Number(c.amount)>0){g.amounts.add(String(c.amount));if(c.amount_source||c.source)g.sources.add(String(c.amount_source||c.source));}}const legacy=pick(b,'legacy_portal_total_coins');if(Number(legacy)>0){g.legacyAmounts.add(String(legacy));for(const src of (b.legacy_portal_sources||[]))g.legacySources.add(String(src));if(!g.legacySources.size){const src=pick(r,'source');if(src)g.legacySources.add(String(src));}}if(b.lifecycle)g.lifecycle=b.lifecycle;const p=pick(b,'people_count','recipient_count');if(g.people===null&&meaningful(p))g.people=p;m.set(key,g)}for(const g of m.values()){g.conflict=g.amounts.size>1;g.amount=g.amounts.size===1?[...g.amounts][0]:null;g.legacyConflict=g.legacyAmounts.size>1;g.legacy=g.legacyAmounts.size===1?[...g.legacyAmounts][0]:null;g.cleanupOnly=!g.amount&&!g.legacy&&g.events.every(r=>String(pick(treasureOf(r),'lifecycle')||'').toLowerCase()==='cleanup')}return [...m.values()]}
function treasureBizLabel(g){const n=Number(g.biz);if(g.business_kind==='portal'||n===4)return tr('portal');if(n===1)return tr('normalTreasure');if(n===19)return 'Super Fan Box';return g.biz??'—'}
function treasureGroupRowHtml(g){const open=expandedKey===g.key,status=g.conflict?'CONFLICT':g.amount?(g.sources.size>1?'verified sources':'single-source'):(g.lifecycle==='cleanup'?'已结束 · 金额未知':'金额未知'),diagSuffix=(!g.amount&&Number(g.candidate1000||0)>0)?` · 1000候选 ${Number(g.candidate1000)}`:'',cls=g.conflict?'bad':!g.amount?'warn':'';let html=`<tr class="expandable ${cls} ${rowClass(g.user_key)}" data-expandkey="${esc(g.key)}"><td><span class="chev">${open?'▼':'▶'}</span>${esc(g.first_time)}</td><td>${userHtmlBy(g.user_key,g.user)}</td><td>${esc(treasureBizLabel(g))}</td><td><b class="${cls}">${esc(g.amount||'未知')}</b><small>${g.amount?` · ${g.sources.size>1?'verified sources':'single-source'}`:''}</small></td><td>${esc(status+diagSuffix)}</td><td>${esc(g.id||'—')}</td><td>${esc(g.events.length)}</td></tr>`;if(open)html+=`<tr class="nested"><td colspan="7"><div class="nestedbox"><div class="muted" style="margin-bottom:7px">人数/领取数: ${esc(g.people??'未知')}</div>${g.events.map((r,i)=>`<div class="nestedline"><b>${esc(i?tr('treasureLater',{n:i+1}):tr('treasureFirst'))}</b> · ${esc(timeOf(r))}<pre>${esc(JSON.stringify(stOf(r),null,2))}</pre></div>`).join('')}</div></td></tr>`;return html}
function renderTreasure(records,force=false){const base=records.filter(r=>kindOf(r)==='treasure_box'),groups=treasureGroupRows(base),filtered=groups.filter(treasureGroupSearch),cols=columnsForPage(),last=base.length?recordKey(base[base.length-1],base.length-1):'',known=groups.filter(g=>meaningful(g.amount)).length,unknown=Math.max(0,groups.length-known);document.getElementById('visibleCount').textContent=searchTerm?tr('visible',{a:filtered.length,b:groups.length}):tr('treasureAmountStats',{records:groups.length,known,unknown});const sig=['treasure',lang,searchTerm,expandedKey,base.length,last,filtered.length,[...pinned].join(',')].join('|');if(force||sig!==lastTableSignature){renderHeader(cols);renderEventRows(filtered,treasureGroupRowHtml);document.getElementById('empty').classList.toggle('hidden',filtered.length!==0);document.getElementById('collapseBtn').classList.toggle('hidden',!expandedKey);lastTableSignature=sig;followRenderedRows(filtered.length)}updateFollowState()}
function columnsForPage(){if(currentPage==='gift')return[['time','time'],['gift_img','image'],['gift_en','English'],['gift_ja','日本語'],['qty','quantity'],['unit','unit'],['total','totalValue'],['user','user']];if(currentPage==='treasure_box')return[['time','time'],['user','user'],['treasure_biz','treasureBiz'],['treasure_total','totalSpend'],['treasure_open','treasureOpen'],['treasure_id','treasureId'],['treasure_events','treasureEvents']];if(currentPage==='comment')return[['time','time'],['user','user'],['moderation','__风险'],['message','comment']];if(currentPage==='emote_chat')return[['time','time'],['user','user'],['emote','details']];if(currentPage==='like')return[['time','time'],['user','user'],['count','eventLikes'],['like_total','tiktokTotal']];if(['join','share','follow'].includes(currentPage))return[['time','time'],['user','user']];if(currentPage==='tt_system')return[['time','time'],['type','type'],['message','content']];if(currentPage==='unknown')return[['time','time'],['type','type'],['user','user'],['message','content']];return[['time','time'],['type','type'],['user','user'],['message','content'],['qty','quantity'],['unit','unit'],['total','totalValue']]}
function tdFor(col,r){if(r._likeGroup){if(col==='time')return esc(r._time);if(col==='user')return userHtmlBy(r._userKey,r._user,r._level);if(col==='count')return esc(r._count);if(col==='like_total')return esc(r._total);return''}const k=kindOf(r),s=stOf(r),g=giftOf(r),b=treasureOf(r);if(col==='time')return esc(timeOf(r));if(col==='type')return typeHtml(k);if(col==='user')return userHtml(r);if(col==='moderation')return moderationCell(r);if(col==='message'){if(k==='gift')return `${giftImageHtml(g)} <span>${esc(giftNameEN(g))}${giftNameJP(g)?` <span class="jp">/ ${esc(giftNameJP(g))}</span>`:''}</span>`;if(k==='comment')return commentCell(r,currentPage==='comment');if(k==='emote_chat')return emoteHtml(r);return `<div class="msg">${esc(pick(s,'message','content')||'')}</div>`}if(col==='gift_img')return giftImageHtml(g);if(col==='gift_en')return esc(giftNameEN(g));if(col==='gift_ja')return `<span class="jp">${esc(giftNameJP(g)||'—')}</span>`;if(col==='emote')return emoteHtml(r);if(col==='qty')return esc(qtyOf(r));if(col==='unit')return esc(unitOf(r));if(col==='total')return esc(totalOf(r));if(col==='count')return esc(pick(s,'count','like_count')||'');if(col==='like_total')return esc(pick(s,'total','total_like_count')||'');if(col==='treasure_id')return esc(pick(b,'envelope_id')||'—');if(col==='treasure_total'){const protocol=pick(b,'diamond_count')??pick(b,'treasure_pool_coins'),legacy=pick(b,'legacy_portal_total_coins'),portal=Number(pick(b,'business_type'))===4;if(portal&&meaningful(legacy))return `<b>${esc(legacy)}</b> <small>${esc(tr('legacyCompat'))} / ${esc(tr('protocolAmount'))} ${esc(protocol??'—')}</small>`;return esc(meaningful(protocol)?protocol:tr('treasureUnknown'))};if(col==='treasure_pool')return esc(pick(b,'treasure_pool_coins')??pick(b,'diamond_count')??'');if(col==='treasure_aux'){const biz=Number(pick(b,'business_type'));return esc(pick(b,'recipient_count')??pick(b,'people_count')??'')}if(col==='treasure_open')return esc(pick(b,'unpack_at')??'');if(col==='treasure_biz'){const biz=Number(pick(b,'business_type'));return esc(biz===4?tr('portal'):biz===1?tr('normalTreasure'):(pick(b,'business_type')??'—'))}return''}
function rowClass(key,r){const a=[];if(pinned.has(String(key)))a.push('pinned');const m=(r&&r._moderation)||{};if(m.flagged)a.push(m.level==='high'?'row-risk-high':'row-risk-medium');return a.join(' ')}function detailRowHtml(r){const key=r._likeGroup?r._userKey:userKey(r),cols=columnsForPage();return `<tr class="${rowClass(key,r)}">${cols.map(c=>`<td>${tdFor(c[0],r)}</td>`).join('')}</tr>`}
function colStorageKey(c){return `tlc_col_${currentPage}_${subview[currentPage]||'detail'}_${c}`}function renderHeader(cols){const header=document.getElementById('theadRow'),tablePage=document.getElementById('tablePage');tablePage.dataset.view=currentPage;tablePage.classList.toggle('follow-layout',isFollowView());const markup=cols.map(c=>`<th data-col="${esc(c[0])}">${esc(c[1].startsWith('__')?c[1].slice(2):tr(c[1]))}<span class="resizer"></span></th>`).join('');const key=colStorageKey(lang);if(header.dataset.layoutKey===key&&header.dataset.markup===markup)return;header.dataset.layoutKey=key;header.dataset.markup=markup;header.innerHTML=markup;for(const th of header.cells){const saved=localStorage.getItem(colStorageKey(th.dataset.col));if(saved){th.style.width=saved+'px';th.style.minWidth=saved+'px'}}initResizers()}
function initResizers(){document.querySelectorAll('#theadRow .resizer').forEach(r=>{r.onmousedown=e=>{e.preventDefault();e.stopPropagation();const th=r.parentElement,start=e.clientX,w=th.getBoundingClientRect().width;const move=ev=>{const nw=Math.max(55,w+ev.clientX-start);th.style.width=nw+'px';th.style.minWidth=nw+'px'};const up=()=>{localStorage.setItem(colStorageKey(th.dataset.col),Math.round(th.getBoundingClientRect().width));document.removeEventListener('mousemove',move);document.removeEventListener('mouseup',up)};document.addEventListener('mousemove',move);document.addEventListener('mouseup',up)}})}
async function refreshAnalytics(force=false){if(!isRankView())return;const now=Date.now();if(!force&&now-lastAnalyticsAt<1300)return;lastAnalyticsAt=now;try{if(historyMode){const d=await api('/api/history_bundle?id='+encodeURIComponent(historyId)+'&range='+encodeURIComponent(rankRange));latestData=d;analyticsData=d.analytics||null;render(d,true)}else{analyticsData=await api('/api/analytics?range='+encodeURIComponent(rankRange));if(latestData)render(latestData,true)}}catch(e){console.error(e)}}
function rankFiltered(arr,fields){if(!searchTerm)return arr;return arr.filter(x=>fields.map(f=>String(x[f]??'')).join(' ').toLowerCase().includes(searchTerm))}
function rankColumns(){if(currentPage==='comment')return[['rank','__#'],['user','user'],['count','commentCount']];if(currentPage==='like')return[['rank','__#'],['user','user'],['count','likeCount']];if(currentPage==='gift'&&subview.gift==='users')return[['rank','__#'],['user','user'],['qty','giftCount'],['value','giftValue']];return[['rank','__#'],['image','image'],['gift','giftName'],['qty','quantity'],['value','totalValue']]}
function rankMainRows(){if(!analyticsData)return[];if(currentPage==='comment')return rankFiltered(analyticsData.comment_users||[],['user','unique_id','display_id']);if(currentPage==='like')return rankFiltered(analyticsData.like_users||[],['user','unique_id','display_id']);if(currentPage==='gift'&&subview.gift==='users')return rankFiltered(analyticsData.gift_users||[],['user','unique_id','display_id']);if(currentPage==='gift'&&subview.gift==='gifts')return rankFiltered(analyticsData.gifts||[],['en','ja','gift_id']);return[]}
function rankCell(c,x,i){if(c==='rank')return i+1;if(c==='user')return userHtmlBy(x.key,x.user,x.level);if(c==='count')return esc(x.count);if(c==='qty')return esc(x.qty);if(c==='value')return esc(x.value);if(c==='image')return giftImageHtml({image:x.image});if(c==='gift')return `${esc(x.en||'Gift')}${x.ja?` <span class="jp">/ ${esc(x.ja)}</span>`:''}`;return''}
function setTimedGiftSort(v){timedGiftSort=v||'time';lastTableSignature='';renderTimedGifts(true)}
function fmtDuration(sec){sec=Math.max(0,Math.floor(Number(sec)||0));const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),ss=sec%60;return(h?h+':':'')+String(m).padStart(2,'0')+':'+String(ss).padStart(2,'0')}
async function startTimedGifts(){try{const mins=Math.max(0,Number(document.getElementById('timedGiftMinutes').value)||0);timedGiftData=await api('/api/gift_timer/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({duration_sec:Math.round(mins*60)})});renderTimedGifts(true)}catch(e){alert(e.message)}}
async function stopTimedGifts(){try{timedGiftData=await api('/api/gift_timer/stop',{method:'POST'});renderTimedGifts(true)}catch(e){alert(e.message)}}
function openGiftTimerWindow(){window.open('/gift_timer_window?lang='+encodeURIComponent(lang),'gift_timer_projection_'+location.port,'width=980,height=700,resizable=yes,scrollbars=yes')}
async function refreshTimedGifts(force=false){if(!isTimedGiftView())return;const now=Date.now();if(!force&&now-lastTimedGiftAt<700)return;lastTimedGiftAt=now;try{timedGiftData=await api('/api/gift_timer');renderTimedGifts(force)}catch(e){console.error(e)}}
function timedSearch(arr,fields){if(!searchTerm)return arr;return arr.filter(x=>fields.map(f=>String(x[f]??'')).join(' ').toLowerCase().includes(searchTerm))}
function renderTimedGifts(force=false){if(!isTimedGiftView())return;const d=timedGiftData||{summary:{},events:[],gift_users:[],gifts:[]},sum=d.summary||{};document.getElementById('timedGiftBar').classList.remove('hidden');document.getElementById('timedGiftTotal').textContent='总额 '+Number(sum.gift_value||0).toLocaleString();const state=!d.started?'未开始':d.active?('计时中 · '+fmtDuration(d.elapsed_sec)+(d.remaining_sec!=null?' · 剩余 '+fmtDuration(d.remaining_sec):'')):('已停止 · '+fmtDuration(d.elapsed_sec));document.getElementById('timedGiftState').textContent=state+' · '+Number(sum.gift_events||0)+' 次 / '+Number(sum.gift_qty||0)+' 件';document.getElementById('timedGiftStartBtn').disabled=!!d.active;document.getElementById('timedGiftStopBtn').disabled=!d.active;document.getElementById('timedGiftSort').value=timedGiftSort;
let rows=[],cols=[];if(timedGiftSort==='users'){rows=timedSearch(d.gift_users||[],['user','unique_id','display_id']);cols=[['rank','__#'],['user','user'],['qty','giftCount'],['value','giftValue']]}else if(timedGiftSort==='gifts'){rows=timedSearch(d.gifts||[],['en','ja','gift_id']);cols=[['rank','__#'],['image','image'],['gift','giftName'],['qty','quantity'],['value','totalValue']]}else if(timedGiftSort==='gift_qty'){rows=timedSearch(d.gifts||[],['en','ja','gift_id']).slice().sort((a,b)=>(Number(b.qty||0)-Number(a.qty||0))||(Number(b.value||0)-Number(a.value||0))||String(a.en||'').localeCompare(String(b.en||'')));cols=[['rank','__#'],['image','image'],['gift','giftName'],['qty','quantity'],['value','totalValue']]}else{rows=timedSearch(d.events||[],['user','unique_id','display_id','en','ja','gift_id']);cols=[['time','time'],['user','user'],['image','image'],['gift','giftName'],['qty','quantity'],['unit','unit'],['value','totalValue']]}
const sig=['timed',timedGiftSort,searchTerm,d.generation,d.active,Math.floor(Number(d.elapsed_sec)||0),rows.length,lang].join('|');if(!force&&sig===lastTableSignature)return;renderHeader(cols);document.getElementById('rows').innerHTML=rows.map((x,i)=>`<tr>${cols.map(c=>{let v='';if(c[0]==='rank')v=i+1;else if(c[0]==='time')v=esc(shortTime(x.time));else if(c[0]==='user')v=userHtmlBy(x.key,x.user,x.level);else if(c[0]==='image')v=giftImageHtml({image:x.image});else if(c[0]==='gift')v=`${esc(x.en||'Gift')}${x.ja?` <span class="jp">/ ${esc(x.ja)}</span>`:''}`;else v=esc(x[c[0]]??'');return `<td>${v}</td>`}).join('')}</tr>`).join('');document.getElementById('empty').classList.toggle('hidden',rows.length!==0);document.getElementById('visibleCount').textContent=tr('pageCount',{n:rows.length});document.getElementById('collapseBtn').classList.add('hidden');lastTableSignature=sig}
function renderRank(force=false){const rows=rankMainRows(),cols=rankColumns();const sig=['rank',currentPage,subview[currentPage],rankRange,searchTerm,expandedKey,lang,[...pinned].join(','),analyticsData&&analyticsData.revision].join('|');if(!force&&sig===lastTableSignature)return;renderHeader(cols);let html='';rows.forEach((x,i)=>{const key=String(x.key||''),open=expandedKey===key,uk=currentPage==='gift'&&subview.gift==='gifts'?'':key;html+=`<tr class="expandable ${rowClass(uk)}" data-expandkey="${esc(key)}"><td><span class="chev">${open?'▼':'▶'}</span>${i+1}</td>${cols.slice(1).map(c=>`<td>${rankCell(c[0],x,i)}</td>`).join('')}</tr>`;if(open)html+=`<tr class="nested"><td colspan="${cols.length}"><div class="nestedbox" id="nested-${esc(key).replace(/[^\w-]/g,'_')}">${nestedHtml(x)}</div></td></tr>`});document.getElementById('rows').innerHTML=html;document.getElementById('empty').classList.toggle('hidden',rows.length!==0);document.getElementById('visibleCount').textContent=tr('pageCount',{n:rows.length});document.getElementById('collapseBtn').classList.toggle('hidden',!expandedKey);if(currentPage==='comment'&&expandedKey)loadCommentDetails(expandedKey);lastTableSignature=sig}
function nestedHtml(x){if(currentPage==='comment')return `<span class="muted">…</span>`;if(currentPage==='gift'&&subview.gift==='users'){const a=x.gifts||[];return a.map(g=>`<div class="nestedline" style="display:grid;grid-template-columns:42px 1fr auto auto;gap:9px;align-items:center">${giftImageHtml({image:g.image})}<span>${esc(g.en)}${g.ja?` <span class="jp">/ ${esc(g.ja)}</span>`:''}</span><span>×${esc(g.qty)}</span><b>${esc(g.value)}</b></div>`).join('')||tr('noData')}if(currentPage==='gift'&&subview.gift==='gifts'){const a=x.users||[];return a.map(u=>{const dk=String(x.key||'')+'␟'+String(u.key||''),open=expandedGiftUserKey===dk,ev=u.events||[];return `<div class="nestedline giftUserDrill" data-drillkey="${esc(dk)}" style="cursor:pointer"><div style="display:grid;grid-template-columns:20px 1fr auto auto;gap:9px;align-items:center"><span class="chev">${open?'▼':'▶'}</span><span>${esc(u.user||'—')}${u.level!==null&&u.level!==undefined?` <span class="leveltag">Lv${esc(u.level)}</span>`:''}</span><span>×${esc(u.qty)}</span><b>${esc(u.value)}</b></div>${open?`<div style="margin:7px 0 2px 20px;border-left:2px solid #38475a;padding-left:10px">${ev.map(e=>`<div style="display:grid;grid-template-columns:92px auto auto 1fr;gap:10px;padding:4px 0"><b>${esc(shortTime(e.time))}</b><span>×${esc(e.qty)}</span><span>${esc(e.value)}</span><span class="muted">${e.msg_id?`MsgID ${esc(e.msg_id)}`:''}</span></div>`).join('')||tr('noData')}</div>`:''}</div>`}).join('')||tr('noData')}return''}
async function loadCommentDetails(key){const id='nested-'+String(key).replace(/[^\w-]/g,'_'),box=document.getElementById(id);if(!box)return;try{const j=await api((historyMode?'/api/history_user_comments?id='+encodeURIComponent(historyId)+'&':'/api/user_comments?')+'key='+encodeURIComponent(key)+'&range='+encodeURIComponent(rankRange));if(expandedKey!==key)return;box.innerHTML=(j.comments||[]).map(c=>`<div class="nestedline"><b style="display:inline-block;width:78px">${esc(shortTime(c.time))}</b>${commentObjectHtml(c)}</div>`).join('')||tr('noData')}catch(e){box.textContent=e.message}}
function shortTime(t){const m=String(t||'').match(/T(\d\d:\d\d:\d\d)/);return m?m[1]:String(t||'').slice(-8)}function commentObjectHtml(c){const t=String(c.message||'').trim(),es=Array.isArray(c.emotes)?c.emotes:[];if(es.length){const imgs=emoteHtml(c);return t?`<div class="msg">${esc(t)}</div>${imgs}`:imgs}return `<span class="msg">${esc(c.message||'')}</span>`}
function sourceVisual(x){x=String(x||'').toLowerCase();if(x==='running'||x==='connected'||x==='receiving')return{label:tr('sourceConnected'),cls:'good'};if(x==='reconnecting')return{label:tr('sourceReconnecting'),cls:'warn'};if(x==='starting'||x==='starting_next'||x==='connecting')return{label:tr('sourceConnecting'),cls:'warn'};if(x==='waiting_next')return{label:tr('statusWaitingNext'),cls:'warn'};if(x==='unavailable')return{label:tr('sourceUnavailable'),cls:'muted'};if(x==='error')return{label:tr('sourceError'),cls:'bad'};if(x==='ended'||x==='stopped'||x==='stopping'||x==='stopping_wait_next')return{label:tr('sourceStopped'),cls:'muted'};return{label:tr('sourceDisabled'),cls:'muted'}}
function monitorTag(auth){const a=(auth&&auth.monitor_account)||{};return a.unique_id?'@'+a.unique_id:(a.nickname||'')}
function setSourceRow(prefix,label,stateName,visible=true,detail=''){const row=document.getElementById(prefix+'SourceRow'),dot=document.getElementById(prefix+'SourceDot'),lab=document.getElementById(prefix+'SourceLabel'),st=document.getElementById(prefix+'SourceState');if(!row)return;row.classList.toggle('hidden',!visible);if(!visible)return;const v=sourceVisual(stateName);lab.textContent=label;dot.className='sourcedot '+v.cls;st.className='srcstate '+v.cls;st.textContent=v.label+(detail?' · '+detail:'');st.title=detail||''}
function auxSourceTitle(name,s){const m={piratetok_js:'直连数据线路 · PirateTok JS',node_connector:'旁路数据线路 · Node Connector',node_connector_auth:'登录旁路 · Node Connector',browser_dom:'页面观察线路 · Browser DOM',tikfinity:'本地宝箱源 · TikFinity'};return m[name]||((s&&s.library)||name)}
function renderAuxSourceRows(aux){const box=document.getElementById('auxSourceRows');if(!box)return;let html='';for(const [name,s] of Object.entries(aux||{})){const st=(s&&((s.connection_state)||(s.state)))||'disabled',v=sourceVisual(st),enabled=!!(s&&s.enabled),reason=String((s&&s.last_reason)||''),count=Number((s&&s.amount_count)||0),detail=[enabled?'AUTO':'可选',count>0?'amount '+count:'',(!enabled&&reason)?(reason.length>36?reason.slice(0,36)+'…':reason):''].filter(Boolean).join(' · ');html+=`<div class="sourcerow"><span class="sourcedot ${v.cls}">●</span><span class="srcname">${esc(auxSourceTitle(name,s))}</span><span class="srcstate ${v.cls}" title="${esc(reason)}">${esc(v.label+(detail?' · '+detail:''))}</span></div>`}box.innerHTML=html}
function render(d,force=false){latestData=d;const state=d.state||{},counts=d.counts||{},integ=d.integrity||{},sum=d.summary||{},proc=d.process||{},rc=state.reconnect||{},auth=state.auth||{},sh=state.shadow||{},direct=state.direct||{};if(historyMode&&state.target)document.getElementById('target').value=state.target;const sm={idle:'statusIdle',starting:'statusStarting',starting_next:'statusStartingNext',running:'statusRunning',reconnecting:'statusReconnecting',stopping:'statusStopping',stopping_wait_next:'statusStoppingWait',waiting_next:'statusWaitingNext',ended:'statusEnded',stopped:'statusStopped',error:'statusError'};let st=historyMode?tr('historyReadOnly'):tr(sm[state.status]||state.status||'');if(!historyMode&&state.status==='reconnecting'){if(!rc.last_connected_at)st=tr('statusRetryStarting');if(rc.attempt)st+=' · '+tr('reconnectAttempt',{n:rc.attempt});if(rc.downtime_seconds!==undefined)st+=' · '+tr(rc.last_connected_at?'reconnectDowntime':'initialWait',{s:Math.floor(Number(rc.downtime_seconds)||0)})}document.getElementById('statusText').textContent=st;document.getElementById('targetLabel').textContent=state.target||'—';document.getElementById('dot').className=historyMode?'warn':state.status==='running'?'good':state.status==='error'?'bad':'muted';const acct=monitorTag(auth),primaryLabel=auth.enabled?tr('sourcePrimaryAuth')+(acct?' · '+acct:''):tr('sourcePrimaryAnon');setSourceRow('primary',primaryLabel,historyMode?'stopped':state.status,true);let shState=sh.connection_state||sh.state||'disabled';if(sh.enabled&&sh.last_heartbeat_at_unix&&Date.now()/1000-Number(sh.last_heartbeat_at_unix)>5&&sh.state==='running')shState='reconnecting';let shDetail='';if(shState==='reconnecting'){if(sh.attempt)shDetail+=tr('reconnectAttempt',{n:sh.attempt});if(sh.last_reason){const r=String(sh.last_reason);shDetail+=(shDetail?' · ':'')+(r.length>48?r.slice(0,48)+'…':r)}}setSourceRow('shadow',tr('sourceShadow'),shState,!historyMode&&!!sh.enabled,shDetail);let dirState=direct.connection_state||direct.state||'disabled';if(direct.enabled&&direct.last_heartbeat_at_unix&&Date.now()/1000-Number(direct.last_heartbeat_at_unix)>5&&direct.state==='running')dirState='reconnecting';let dirDetail='';if(direct.library_version)dirDetail='v'+direct.library_version;if(Number(direct.amount_count||0)>0)dirDetail+=(dirDetail?' · ':'')+'amount '+Number(direct.amount_count);if(Number(direct.target_1000_high_confidence_count||0)>0)dirDetail+=(dirDetail?' · ':'')+'1000-hi '+Number(direct.target_1000_high_confidence_count);if(direct.last_reason&&dirState!=='running'&&dirState!=='connected'){const r=String(direct.last_reason);dirDetail+=(dirDetail?' · ':'')+(r.length>48?r.slice(0,48)+'…':r)}setSourceRow('direct',tr('sourceDirect'),dirState,!historyMode&&!!direct.enabled,dirDetail);renderAuxSourceRows(historyMode?{}:(state.aux_sources||{}));document.getElementById('instanceLabel').textContent=`${tr('instance')} ${d.instance_id||'__INSTANCE__'} · ${tr('port')} ${d.gui_port||location.port}`;document.getElementById('sessionLine').textContent=`${tr('session')}：${state.session_dir||'—'}`;document.getElementById('startBtn').disabled=historyMode||['starting','starting_next','running','reconnecting','stopping','stopping_wait_next'].includes(state.status);document.getElementById('stopBtn').disabled=historyMode||!['starting','starting_next','running','reconnecting','stopping_wait_next','waiting_next','ended','stopped'].includes(state.status);
const total=Object.values(counts).reduce((a,b)=>a+(Number(b)||0),0);document.getElementById('b-all').textContent=total;const bc=document.getElementById('b-comment');if(bc)bc.textContent=Number(counts.comment||0)+Number(counts.emote_chat||0);for(const k of ['gift','join','like','share','follow','tt_system','unknown']){const e=document.getElementById('b-'+k);if(e)e.textContent=Number(counts[k]||0)}const tb=document.getElementById('b-treasure_box');if(tb)tb.textContent=Number(sum.treasure_boxes??counts.treasure_box??0);document.getElementById('d-comments').textContent=sum.comment_events||0;document.getElementById('d-comment-users').textContent=sum.comment_users||0;document.getElementById('d-gift-value').textContent=sum.gift_value||0;document.getElementById('d-gift-users').textContent=sum.gift_users||0;document.getElementById('d-likes').textContent=sum.likes||0;document.getElementById('d-share-sum').textContent=sum.share||0;document.getElementById('d-follow-sum').textContent=sum.follow||0;document.getElementById('d-treasure-sum').textContent=sum.treasure_boxes||0;document.getElementById('d-rate').textContent=sum.events_per_min||0;
document.getElementById('dashIntegrity').innerHTML=`All <b>${integ.events_all_lines||0}</b>　Raw <b>${integ.events_raw_lines||0}</b>　Clean <b>${integ.events_clean_lines||0}</b><br>${esc(integ.note||'')} ${d.truncated?`<span class="warn">${esc(tr('guiRecent',{n:d.recent_limit}))}</span>`:''}`;document.getElementById('i-all').textContent=integ.events_all_lines||0;document.getElementById('i-raw').textContent=integ.events_raw_lines||0;document.getElementById('i-clean').textContent=integ.events_clean_lines||0;const hidden=integ.hidden||{};let detail=`<b>${esc(integ.note||'')}</b><br>`;const hs=Object.entries(hidden).filter(([k,v])=>Number(v)>0&&(k.includes('hidden')||k.includes('skipped')||k.includes('duplicate')||k.includes('error')));detail+=hs.length?'<br>'+hs.map(([k,v])=>`${esc(k)}：${esc(v)}`).join('<br>'):'';if(d.invalid_clean_lines)detail+=`<br><span class="bad">Clean parse errors: ${d.invalid_clean_lines}</span>`;document.getElementById('integrityDetail').innerHTML=detail;updateHealthBanner(proc,state);
if(['dashboard','integrity','gift_catalog'].includes(currentPage)){lastExportRecords=[];lastExportMode='none';updateFollowState();return}if(isTimedGiftView()){lastExportRecords=[];lastExportMode='rank';refreshTimedGifts(false);renderTimedGifts(force);updateFollowState();return}if(currentPage==='treasure_box'){lastExportRecords=(d.records||[]).slice();lastExportMode='detail';renderTreasure(d.records||[],force);return}if(isRankView()){lastExportRecords=[];lastExportMode='rank';if(!analyticsData)refreshAnalytics(true);else renderRank(force);updateFollowState();return}const records=d.records||[],base=pageBase(records),filtered=pageFiltered(records),cols=columnsForPage();lastExportRecords=filtered.slice();lastExportMode='detail';document.getElementById('visibleCount').textContent=searchTerm?tr('visible',{a:filtered.length,b:base.length}):tr('pageCount',{n:base.length});const tail=filtered[filtered.length-1];const newKey=tail?recordKey(tail,filtered.length-1):'';const signature=[currentPage,subview[currentPage],lang,showLikesAll,searchTerm,filtered.length,newKey,tail?._count,tail?._total,[...pinned].join(','),d.moderation_revision||0].join('|');if(force||signature!==lastTableSignature){renderHeader(cols);renderEventRows(filtered,detailRowHtml);document.getElementById('empty').classList.toggle('hidden',filtered.length!==0);followRenderedRows(base.length);lastTableSignature=signature}updateFollowState()}
function effectiveShadowState(sh){let ss=String((sh&&sh.connection_state)||(sh&&sh.state)||'disabled').toLowerCase();if(sh&&sh.enabled&&sh.last_heartbeat_at_unix&&Date.now()/1000-Number(sh.last_heartbeat_at_unix)>5&&sh.state==='running')ss='reconnecting';return ss}
function strictSystemHealth(state,p){state=state||{};p=p||{};const auth=state.auth||{},sh=state.shadow||{},direct=state.direct||{},rc=state.reconnect||{},v3=state.v3||{},active=['starting','running','reconnecting'].includes(String(state.status||''));if(!active)return{level:'normal',message:''};let level='normal',issues=[];const primary=String(state.status||'');if(primary!=='running'){level=primary==='error'?'bad':'warn';issues.push(tr('healthPrimaryNotNormal',{state:sourceVisual(primary).label}))}const expectShadow=!!auth.enabled;if(expectShadow){const ss=effectiveShadowState(sh);if(!sh.enabled){if(level==='normal')level='warn';issues.push(tr('healthShadowMissing'))}else if(ss!=='running'){if(ss==='error')level='bad';else if(level==='normal')level='warn';let detail=sourceVisual(ss).label;if(sh.error_class)detail+=' / '+sh.error_class;if(sh.attempt)detail+=' / '+tr('reconnectAttempt',{n:sh.attempt});issues.push(tr('healthShadowNotNormal',{state:detail}))}else if(Number(sh.disconnect_count||0)>0){if(level==='normal')level='warn';issues.push(tr('healthShadowRecovered',{n:Number(sh.disconnect_count||0)}))}}const ds=(direct.connection_state||direct.state||'disabled');let de=String(ds).toLowerCase();if(direct.enabled&&direct.last_heartbeat_at_unix&&Date.now()/1000-Number(direct.last_heartbeat_at_unix)>5&&String(direct.state||'').toLowerCase()==='running')de='reconnecting';if(!direct.enabled){if(level==='normal')level='warn';issues.push(tr('healthDirectMissing'))}else if(!['running','connected'].includes(de)){if(de==='error')level='bad';else if(level==='normal')level='warn';let detail=sourceVisual(de).label;if(direct.error_class)detail+=' / '+direct.error_class;if(direct.last_reason){let r=String(direct.last_reason);detail+=' / '+(r.length>60?r.slice(0,60)+'…':r)}issues.push(tr('healthDirectNotNormal',{state:detail}))}if(Number(direct.handler_error_count||0)>0){if(level==='normal')level='warn';issues.push(tr('healthDirectNotNormal',{state:'handler errors '+Number(direct.handler_error_count)}))}if(Number(rc.disconnect_count||0)>0&&primary==='running'){if(level==='normal')level='warn';issues.push(tr('healthPrimaryRecovered',{n:Number(rc.disconnect_count||0)}))}if(v3&&Object.keys(v3).length){if(v3.pipeline_error){level='bad';issues.push(tr('healthV3Pipeline',{e:String(v3.pipeline_error).slice(0,120)}))}if(v3.storage_error_active){level='bad';issues.push('V3 storage currently unhealthy · historical errors: '+Number(v3.store_errors||0))}else if(Number(v3.store_errors||0)>0){if(level==='normal')level='warn';issues.push('V3 storage had '+Number(v3.store_errors||0)+' recovered error(s) this session')}if(Number(v3.pipeline_backlog_bytes||0)>524288){if(level==='normal')level='warn';issues.push('Canonical backlog '+Math.round(Number(v3.pipeline_backlog_bytes||0)/1024)+' KB')}const incidents=Array.isArray(v3.active_incidents)?v3.active_incidents:[];if(incidents.some(x=>String(x.severity||'').toLowerCase()==='bad'))level='bad';else if(incidents.length&&level==='normal')level='warn';for(const x of incidents.slice(0,3)){issues.push('['+String(x.code||x.component||'INCIDENT')+'] '+String(x.message||''))}if(v3.current_full_health===false){if(level==='normal')level='warn';issues.push(tr('healthV3Current'))}if(v3.session_had_incident){if(level==='normal')level='warn';issues.push(tr('healthV3Historical'))}const cov=v3.coverage||{},wr=(cov.window_match_ratio!==null&&cov.window_match_ratio!==undefined)?cov.window_match_ratio:cov.match_ratio,wa=Number(cov.window_auth_strong||cov.auth_strong||0),wb=Number(cov.window_anon_strong||cov.anon_strong||0);if(wr!==null&&wr!==undefined&&Math.min(wa,wb)>=50&&Number(wr)<0.85){if(level==='normal')level='warn';issues.push(tr('healthV3Coverage',{r:(Number(wr)*100).toFixed(1)+'%'}))}const hd=v3.health_dimensions||{};if(hd.progress==='stalled'){level='bad';issues.push('V3 progress stalled')}if(hd.completeness==='incomplete'&&level==='normal')level='warn'}const ph=(p.health||{});if(ph.level==='bad'){level='bad';issues.push(ph.message||tr('healthProcessBad'))}else if(ph.level==='warn'){if(level==='normal')level='warn';issues.push(ph.message||tr('healthProcessWarn'))}issues=[...new Set(issues)];if(!issues.length)return{level:'normal',message:''};const availability=primary==='running'?tr('healthAvailabilityOk'):tr('healthAvailabilityRisk');const integrity=(v3&&Object.keys(v3).length)?(v3.integrity==='full'?tr('healthIntegrityFull'):tr('healthIntegrityPartial')):(expectShadow&&effectiveShadowState(sh)==='running'&&Number(sh.disconnect_count||0)===0&&primary==='running'&&Number(rc.disconnect_count||0)===0?tr('healthIntegrityFull'):tr('healthIntegrityPartial'));return{level,message:tr('healthNotFull')+'：'+issues.join('；')+'。 '+availability+' · '+integrity}}
function updateHealthBanner(p,state){const b=document.getElementById('healthBanner'),h=strictSystemHealth(state,p);if(!h.message||h.level==='normal'){b.classList.add('hidden');b.textContent='';return}b.innerHTML=esc(h.message)+' <span class="healthmeta">'+esc(tr('healthClickDetails'))+'</span>';b.className='healthbar'+(h.level==='bad'?' bad':'')}
function userRecentlyScrolled(){return lastUserScrollAt>0&&Date.now()-lastUserScrollAt<HOLD_MS}
function isFollowView(){
  return !['dashboard','integrity','gift_catalog','member'].includes(currentPage)&&!isRankView()
}
function setTableScrollTop(el,position){
  el.scrollTop=position;
  lastTableScrollTop=el.scrollTop;
}
let renderedEventRows=[];
let renderedEventView='',continueEventView=false,followAnimation=0;
function stopFollowAnimation(){
  cancelAnimationFrame(followAnimation);
  followAnimation=0;
}
function scrollToNewRows(el){
  stopFollowAnimation();
  const end=Math.max(0,el.scrollHeight-el.clientHeight);
  const start=el.scrollTop;
  if(historyMode||!continueEventView||Math.abs(end-start)>el.clientHeight||
      matchMedia('(prefers-reduced-motion: reduce)').matches||Math.abs(end-start)<2){
    setTableScrollTop(el,end);
    return;
  }
  const started=performance.now();
  function step(now){
    const progress=Math.min(1,(now-started)/170);
    setTableScrollTop(el,start+(end-start)*(1-Math.pow(1-progress,3)));
    followAnimation=progress<1?requestAnimationFrame(step):0;
  }
  followAnimation=requestAnimationFrame(step);
}
function renderEventRows(records,rowHtml){
  const tablePage=document.getElementById('tablePage');
  const body=document.getElementById('rows');
  const view=colStorageKey(lang);
  const hasRows=renderedEventRows[0]?.nodes[0]?.parentNode===body;
  continueEventView=hasRows&&renderedEventView===view;
  const anchor=continueEventView&&tablePage.scrollTop>0?visibleEventRow(tablePage,body):null;
  stopFollowAnimation();
  const anchorTop=anchor?.getBoundingClientRect().top;
  const reusable=new Map();
  if(hasRows){
    for(let i=renderedEventRows.length-1;i>=0;i--){
      const group=renderedEventRows[i];
      if(!reusable.has(group.html))reusable.set(group.html,[]);
      reusable.get(group.html).push(group);
    }
  }else if(body.firstChild){
    body.replaceChildren();
  }
  const missing=[];
  const next=records.map(record=>{
    const html=rowHtml(record);
    const group=reusable.get(html)?.pop();
    if(group)return group;
    const replacement={html,nodes:[]};
    missing.push(replacement);
    return replacement;
  });
  if(missing.length){
    // Parse new groups together and keep expanded rows with their parent entry.
    const template=document.createElement('template');
    template.innerHTML='<table>'+missing.map(group=>'<tbody>'+group.html+'</tbody>').join('')+'</table>';
    const groups=template.content.firstElementChild.tBodies;
    missing.forEach((group,index)=>{group.nodes=Array.from(groups[index].rows)});
  }
  for(const unused of reusable.values()){
    for(const group of unused)for(const row of group.nodes)row.remove();
  }
  let cursor=body.firstChild;
  const additions=document.createDocumentFragment();
  for(const group of next){
    for(const row of group.nodes){
      if(row===cursor){
        if(additions.firstChild)body.insertBefore(additions,cursor);
        cursor=cursor.nextSibling;
      }else{
        additions.appendChild(row);
      }
    }
  }
  if(additions.firstChild)body.insertBefore(additions,cursor);
  renderedEventRows=next;
  renderedEventView=view;
  if(anchor?.parentNode===body){
    setTableScrollTop(tablePage,tablePage.scrollTop+anchor.getBoundingClientRect().top-anchorTop);
  }
}
function visibleEventRow(tablePage,body){
  const top=tablePage.getBoundingClientRect().top+body.previousElementSibling.getBoundingClientRect().height;
  const rows=body.rows;
  let start=0,end=rows.length;
  while(start<end){
    const middle=(start+end)>>1;
    if(rows[middle].getBoundingClientRect().bottom<=top)start=middle+1;
    else end=middle;
  }
  return rows[start]||null;
}
function followRenderedRows(total){
  const el=document.getElementById('tablePage');
  if(userRecentlyScrolled()){
    pendingCount+=Math.max(0,total-lastPageTotal);
    lastTableScrollTop=el.scrollTop;
  }else{
    pendingCount=0;
    scrollToNewRows(el);
  }
  lastPageTotal=total;
}
function jumpLatest(){
  stopFollowAnimation();
  const el=document.getElementById('tablePage');
  lastUserScrollAt=0;
  pendingCount=0;
  setTableScrollTop(el,el.scrollHeight);
  updateFollowState();
}
function updateFollowState(){
  const el=document.getElementById('tablePage'),f=document.getElementById('followState'),pill=document.getElementById('newPill');
  if(!isFollowView()){
    stopFollowAnimation();
    f.textContent='';
    pill.classList.add('hidden');
    return;
  }
  if(lastUserScrollAt&&!userRecentlyScrolled()){
    lastUserScrollAt=0;
    pendingCount=0;
    setTableScrollTop(el,el.scrollHeight);
  }
  const paused=userRecentlyScrolled();
  f.textContent=paused?tr('autoPaused',{s:Math.ceil((HOLD_MS-(Date.now()-lastUserScrollAt))/1000)}):tr('autoLatest');
  f.className=paused?'follow-state paused':'follow-state';
  pill.classList.toggle('hidden',!paused||pendingCount===0);
  if(paused&&pendingCount>0)pill.textContent=tr('newEvents',{n:pendingCount});
}
document.getElementById('tablePage').addEventListener('scroll',event=>{
  const el=event.currentTarget;
  if(!isFollowView()||el.scrollTop===lastTableScrollTop)return;
  stopFollowAnimation();
  lastTableScrollTop=el.scrollTop;
  if(el.scrollHeight-el.scrollTop-el.clientHeight<=1){
    lastUserScrollAt=0;
    pendingCount=0;
  }else{
    lastUserScrollAt=Date.now();
  }
  updateFollowState();
},{passive:true});
document.getElementById('tablePage').addEventListener('click',e=>{const gd=e.target.closest('.giftUserDrill');if(gd){e.stopPropagation();const k=gd.dataset.drillkey||'';expandedGiftUserKey=expandedGiftUserKey===k?'':k;lastTableSignature='';if(latestData)render(latestData,true);return}const u=e.target.closest('.userlink');if(u){e.stopPropagation();if(e.altKey)openUserCard(u.dataset.userkey);else openAudienceUserFromKey(u.dataset.userkey);return}const t=e.target.closest('.emoteToggle');if(t){e.stopPropagation();const d=t.nextElementSibling;if(d)d.classList.toggle('hidden');return}const row=e.target.closest('tr[data-expandkey]');if(row){const k=row.dataset.expandkey;expandedKey=expandedKey===k?'':k;expandedGiftUserKey='';buildSubtabs();if(latestData)render(latestData,true)}});
async function openUserCard(key){if(!key)return;try{const j=await api((historyMode?'/api/history_user?id='+encodeURIComponent(historyId)+'&':'/api/user?')+'key='+encodeURIComponent(key));const u=j.user;if(!u)return;const isPin=pinned.has(key);openModal(tr('userCard'),`<div class="statgrid"><div class="stat"><div class="k">${tr('user')}</div><div class="v" data-avatar-uid="${esc(dbStableUserId(key))}">${esc(u.user)} ${u.level!==null&&u.level!==undefined?`Lv${esc(u.level)}`:''}</div></div><div class="stat"><div class="k">${tr('commentCount')}</div><div class="v">${u.comments}</div></div><div class="stat"><div class="k">${tr('likeCount')}</div><div class="v">${u.likes}</div></div><div class="stat"><div class="k">${tr('giftCount')}</div><div class="v">${u.gift_qty}</div></div><div class="stat"><div class="k">${tr('giftValue')}</div><div class="v">${u.gift_value}</div></div><div class="stat"><div class="k">${tr('giftTypes')}</div><div class="v">${u.gift_types}</div></div><div class="stat"><div class="k">${tr('firstSeen')}</div><div class="v">${esc(shortTime(u.first))}</div></div><div class="stat"><div class="k">${tr('lastSeen')}</div><div class="v">${esc(shortTime(u.last))}</div></div><div class="stat"><div class="k">${tr('shares')} / ${tr('follows')}</div><div class="v">${u.shares} / ${u.follows}</div></div><div class="stat"><div class="k">${tr('treasureCount')}</div><div class="v">${u.treasure_boxes||0}</div></div></div><div id="dbUserSummary" class="integrity-list" style="margin-top:12px">历史信息异步加载中……</div><div class="modalactions"><button id="pinUserBtn">${isPin?tr('unpin'):tr('pin')}</button><button id="activityBtn">${tr('viewActivity')} · 跨场次</button><button id="currentActivityBtn">仅查看本场</button></div>`);document.getElementById('pinUserBtn').onclick=()=>{togglePin(key);closeModal()};document.getElementById('activityBtn').onclick=()=>openAudienceUserFromKey(key);document.getElementById('currentActivityBtn').onclick=()=>{closeModal();setPage('all');const q=u.unique_id||u.user;document.getElementById('searchBox').value=q;searchTerm=String(q).toLowerCase();lastTableSignature='';render(latestData,true)};showCachedUserSummary(u,key)}catch(e){alert(e.message)}}
function togglePin(key){if(pinned.has(key))pinned.delete(key);else pinned.add(key);localStorage.setItem('tlc_pinned_users',JSON.stringify([...pinned]));lastTableSignature='';if(latestData)render(latestData,true)}
function openModal(title,html){document.getElementById('modalTitle').textContent=title;document.getElementById('modalBody').innerHTML=html;document.getElementById('modalBack').classList.remove('hidden')}function closeModal(){document.getElementById('modalBack').classList.add('hidden');document.querySelector('#modalBody iframe')?.remove()}
function fmtUptime(sec){sec=Number(sec)||0;const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),s=sec%60;return `${h}h ${m}m ${s}s`}function stat(k,v){return `<div class="stat"><div class="k">${esc(k)}</div><div class="v">${esc(v??'—')}</div></div>`}
function sourceCard(title,stateName,meta=[]){const v=sourceVisual(stateName);return `<div class="sourcecard"><div class="head"><span class="${v.cls}">●</span><span>${esc(title)}</span><span class="${v.cls}" style="margin-left:auto">${esc(v.label)}</span></div><div class="meta">${meta.filter(Boolean).map(x=>esc(x)).join('<br>')||'—'}</div></div>`}
function openProcessModal(){const p=(latestData&&latestData.process)||{},state=(latestData&&latestData.state)||{},rc=state.reconnect||{},auth=state.auth||{},sh=state.shadow||{},direct=state.direct||{};const strictH=strictSystemHealth(state,p),health=strictH.level==='bad'?tr('healthBad'):strictH.level==='warn'?tr('healthWarn'):tr('healthNormal');const acct=monitorTag(auth),primaryTitle=auth.enabled?tr('sourcePrimaryAuth')+(acct?' · '+acct:''):tr('sourcePrimaryAnon');const tailLabel=key=>{const sec=state.v3?.tails?.[key]?.last_line_at_unix;return sec?(lang==='zh'?'最近源记录':lang==='ja'?'最終記録':'Last source record')+': '+formatJST(new Date(sec*1000).toISOString()):''};const primaryHost=(rc.transport&&rc.transport.host)||'',primaryMeta=[tailLabel(auth.enabled?'authenticated':'anonymous'),auth.enabled&&auth.target_idc?'IDC: '+auth.target_idc:'',primaryHost?tr('sourceHost')+': '+primaryHost:'',rc.last_connected_at?(lang==='zh'?'最近连接':lang==='ja'?'最終接続':'Last connected')+': '+rc.last_connected_at:'',rc.disconnect_count?tr('sourceReconnecting')+': '+rc.disconnect_count:''];let routes=(strictH.message?`<div class="healthbar${strictH.level==='bad'?' bad':''}" style="margin:0 0 12px;border:1px solid;cursor:default">${esc(strictH.message)}</div>`:'')+`<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin-bottom:12px">${sourceCard(primaryTitle,rc.connection_state||state.status,primaryMeta)}`;if(sh.enabled){let ss=effectiveShadowState(sh);routes+=sourceCard(tr('sourceShadow'),ss,[tailLabel('anonymous'),sh.host?tr('sourceHost')+': '+sh.host:'',sh.pid?'PID: '+sh.pid:'',sh.last_connected_at?(lang==='zh'?'最近连接':lang==='ja'?'最終接続':'Last connected')+': '+sh.last_connected_at:'',sh.disconnect_count?'disconnects: '+sh.disconnect_count:'',sh.error_class?'error: '+sh.error_class:'',sh.last_reason?'reason: '+sh.last_reason:''])}if(direct.enabled){let ds=direct.connection_state||direct.state||'disabled';if(direct.last_heartbeat_at_unix&&Date.now()/1000-Number(direct.last_heartbeat_at_unix)>5&&direct.state==='running')ds='reconnecting';routes+=sourceCard(tr('sourceDirect'),ds,[direct.library?direct.library+(direct.library_version?' '+direct.library_version:''):'',direct.pid?'PID: '+direct.pid:'',direct.room_id?'RoomID: '+direct.room_id:'',direct.last_event_at?tr('lastEvent')+': '+direct.last_event_at:'','decoded events: '+Number(direct.event_count||0),'envelopes: '+Number(direct.envelope_count||0),'amount observations: '+Number(direct.amount_count||0),'exact-1000 candidates: '+Number(direct.target_1000_candidate_count||0)+' · high '+Number(direct.target_1000_high_confidence_count||0)+' · context '+Number(direct.target_1000_context_count||0)+' · suppressed '+Number(direct.target_1000_suppressed_count||0),Number(direct.handler_error_count||0)?'handler errors: '+Number(direct.handler_error_count||0):'',Number(direct.manifest_error_count||0)?'manifest write recoveries: '+Number(direct.manifest_error_count||0):'',direct.error_class?'error: '+direct.error_class:'',direct.last_reason?'reason: '+direct.last_reason:''])}for(const [an,as] of Object.entries(state.aux_sources||{})){let ast=as.connection_state||as.state||'disabled';routes+=sourceCard(auxSourceTitle(an,as)+(as.optional?' · optional':''),ast,[as.library||'',as.pid?'PID: '+as.pid:'',as.room_id?'RoomID: '+as.room_id:'',as.endpoint?'endpoint: '+as.endpoint:'',as.last_event_at?tr('lastEvent')+': '+as.last_event_at:'','events: '+Number(as.event_count||0),'envelopes: '+Number(as.envelope_count||0),'amount observations: '+Number(as.amount_count||0),Number(as.handler_error_count||0)?'handler errors: '+Number(as.handler_error_count||0):'',as.error_class?'error: '+as.error_class:'',as.last_reason?'reason: '+as.last_reason:'',as.last_diagnostic?'diagnostic: '+JSON.stringify(as.last_diagnostic):''])}routes+='</div>';const v3=state.v3||{},cov=v3.coverage||{};let v3block='';if(v3&&Object.keys(v3).length){const ratio=(cov.match_ratio===null||cov.match_ratio===undefined)?'—':(Number(cov.match_ratio)*100).toFixed(2)+'%',wratio=(cov.window_match_ratio===null||cov.window_match_ratio===undefined)?'—':(Number(cov.window_match_ratio)*100).toFixed(2)+'%',hd=v3.health_dimensions||{},dbc=v3.db_counts||{},sc=v3.storage_compaction||{},scText=sc.saved_bytes?((Number(sc.saved_bytes)/1048576).toFixed(1)+' MB ('+(Number(sc.saved_ratio||0)*100).toFixed(1)+'%)'):(sc.error?('failed: '+sc.error):(v3.running?'pending until session stop':'—'));v3block=`<details class="integrity-list" style="margin-bottom:12px" ${strictH.level==='normal'?'':'open'}><summary>V3 Canonical / Integrity</summary>Current: ${esc(v3.current_full_health?'OK':hd.readiness||'—')} · Session integrity: ${esc(v3.integrity||'—')} · Availability: ${esc(hd.availability||'—')} · Readiness: ${esc(hd.readiness||'—')} · Progress: ${esc(hd.progress||'—')} · Completeness: ${esc(hd.completeness||'—')}<br>Strong-ID session: ${esc(ratio)} · rolling ${Number(cov.window_sec||120)}s: ${esc(wratio)}<br>AUTH/ANON/Common session: ${Number(cov.auth_strong||0).toLocaleString()} / ${Number(cov.anon_strong||0).toLocaleString()} / ${Number(cov.common_strong||0).toLocaleString()}<br>AUTH/ANON/Common rolling: ${Number(cov.window_auth_strong||0).toLocaleString()} / ${Number(cov.window_anon_strong||0).toLocaleString()} / ${Number(cov.window_common_strong||0).toLocaleString()}<br>Canonical: ${Number(v3.canonical_count||0).toLocaleString()} · Projection: ${Number(v3.projection_count||0).toLocaleString()} · Late updates: ${Number(v3.late_updates||0).toLocaleString()} · Projection gen: ${Number(v3.projection_generation||0)} · Backlog: ${Math.round(Number(v3.pipeline_backlog_bytes||0)/1024).toLocaleString()} KB<br>Gift invariant: DB ${Number((v3.gift_accounting||{}).canonical_count||0).toLocaleString()} / ${Number((v3.gift_accounting||{}).canonical_value||0).toLocaleString()} · Live ${Number(v3.projection_gift_count||0).toLocaleString()} / ${Number(v3.projection_gift_value||0).toLocaleString()}<br>Revisions: ${Number(dbc.canonical_revisions||0).toLocaleString()} · Quarantine: ${Number(dbc.quarantine_records||0).toLocaleString()}<br>Storage compaction: ${esc(scText)}<br>SQLite tx: mode=${esc(String((v3.db_transaction||{}).isolation_level===null?'explicit/autocommit':(v3.db_transaction||{}).isolation_level||'—'))} · in_tx=${esc(String(!!(v3.db_transaction||{}).in_transaction))} · depth=${Number((v3.db_transaction||{}).batch_depth||0)} · orphan recovery=${Number((v3.db_transaction||{}).orphan_transaction_recoveries||0)} · failures=${Number((v3.db_transaction||{}).transaction_failures||0)}<br>Active incidents: ${Number((v3.active_incidents||[]).length)} · Session incidents: ${Number((v3.recent_incidents||[]).length)}${(v3.active_incidents||[]).length?'<br><br><b>Active incident details</b><br>'+v3.active_incidents.slice(0,8).map(x=>'['+esc(x.severity||'')+'] '+esc(x.code||'')+' · '+esc(x.message||'')).join('<br>'):''}</details>`}let html=routes+v3block+`<div class="statgrid">${stat('Status',health+' · '+tr(({idle:'statusIdle',starting:'statusStarting',starting_next:'statusStartingNext',running:'statusRunning',reconnecting:'statusReconnecting',stopping:'statusStopping',stopping_wait_next:'statusStoppingWait',waiting_next:'statusWaitingNext',ended:'statusEnded',stopped:'statusStopped',error:'statusError'})[p.status]||p.status||''))}${stat('Version','v'+(p.version||'__VERSION__'))}${stat(tr('instance'),p.instance_id||'__INSTANCE__')}${stat(tr('pid'),p.pid)}${stat(tr('port'),p.port)}${stat(tr('uptime'),fmtUptime(p.uptime_sec))}${stat(tr('cpu'),p.available?(p.cpu_percent+'%'):'—')}${stat(tr('memory'),p.available?(p.memory_mb+' MB'):'—')}${stat(tr('memoryPct'),p.available?(p.memory_percent+'%'):'—')}${stat(tr('systemMemory'),p.available?(p.system_memory_percent+'%'):'—')}${stat(tr('threads'),p.threads??'—')}${stat(tr('diskRead'),p.read_human||'—')}${stat(tr('diskWrite'),p.write_human||'—')}${stat(tr('lastEvent'),shortTime(p.last_event)||'—')}${stat(tr('eventRate'),p.event_rate||0)}${stat(tr('lag'),p.cache_lag_bytes?Math.round(p.cache_lag_bytes/1024)+' KB':'0 KB')}</div><div class="integrity-list"><b>${tr('files')}</b><br>`;for(const [k,v] of Object.entries(p.files_human||{}))html+=`${esc(k)}：${esc(v)}<br>`;html+=`<br><b>${tr('session')}</b><br>${esc(p.session_dir||'—')}</div>`;if(rc.last_reason)html+='<p>'+esc(rc.last_reason)+'</p>';if(rc.transport)html+='<pre>'+esc(JSON.stringify(rc.transport,null,2))+'</pre>';openModal(tr('processTitle'),html)}
function csvCell(v){if(v===undefined||v===null)return'""';if(typeof v==='object')v=JSON.stringify(v);return'"'+String(v).replaceAll('"','""').replaceAll('\r',' ').replaceAll('\n',' ')+'"'}
function richExportHeaders(){return['CapturedAt','CreateTime','CollectorSessionID','RoomID','MsgID','Kind','Type','EventSubtype','RawEventClass','Nickname','UserLevel','UniqueID','DisplayID','UserID','SecUID','FanClub','FanClubLevel','Content','OriginalMessage','Language','ContentKind','UnrecognizedEmote','EmoteNames','EmoteIDs','EmoteImageURLs','GiftID','GiftNameEN','GiftNameJA','GiftQuantity','GiftUnitValue','GiftTotalValue','EnvelopeID','EnvelopeBusinessType','EnvelopeBusinessKind','EnvelopeLifecycle','EnvelopeDiamonds','EnvelopePeople','EnvelopeTotalSpendCoins','EnvelopeTreasurePoolCoins','EnvelopePromotionCoins','EnvelopeRecipientCount','EnvelopeUnpackAt','EnvelopeCreateAt','EnvelopeSenderUserID','EnvelopeSenderName','EnvelopeRoomID','EnvelopeDisplay','EnvelopeCorrelation','PortalResultMessage','PortalResultMethod','PortalPayloadFingerprint','PortalMatchedCollectorSessionID','StatusPhase','StatusReason','StatusAttempt','StatusDelaySeconds','StatusDowntimeSeconds','StatusDisconnectCount','SystemDecoded','SystemCommonMethod','LikeCount','LikeTotal']}
function richExportRow(r){const s=stOf(r),u=userObj(r),g=giftOf(r),e=treasureOf(r),pr=portalResultOf(r),sys=pick(s,'system')||{},ems=emotesOf(r);const emNames=ems.map(x=>pick(x,'name','display_name')).filter(Boolean),emIds=ems.map(x=>pick(x,'emote_id','id')).filter(Boolean),emUrls=ems.map(x=>emoteImageUrl(x)).filter(Boolean);const msg=String(pick(s,'message','content')||''),markerOnly=Boolean(msg)&&/^[\uFFFC\uFFFD\s]+$/.test(msg);const content=(ems.length&&(!msg.trim()||markerOnly))?'[EMOTE: '+emIds.join(', ')+']':(msg.trim()?msg:(kindOf(r)==='status'?[pick(s,'phase'),pick(s,'reason')].filter(Boolean).join(' / '):(kindOf(r)==='connect'||kindOf(r)==='disconnect'?semanticKindOf(r):'')));const qty=Number(pick(g,'quantity','repeat_count')||1),unit=Number(pick(g,'diamond_count','unit_value')||0);return[
pick(r,'captured_at','time','timestamp'),pick(r,'create_time'),pick(r,'collector_session_id'),pick(r,'room_id'),msgIdOf(r),kindOf(r),semanticKindOf(r),pick(s,'event_subtype'),pick(r,'raw_event_class'),pick(u,'nickname'),pick(u,'user_level'),pick(u,'unique_id'),pick(u,'display_id'),pick(u,'user_id','id'),pick(u,'sec_uid'),pick(u,'fan_club_name'),pick(u,'fan_club_level'),content,pick(s,'original_message'),pick(s,'language'),pick(s,'content_kind'),Boolean(pick(s,'unrecognized_emote')),emNames.join(' | '),emIds.join(' | '),emUrls.join(' | '),pick(g,'gift_id','id'),giftNameEN(g),giftNameJP(g),pick(g,'quantity','repeat_count')||'',pick(g,'diamond_count','unit_value')||'',(Number.isFinite(qty)&&Number.isFinite(unit)?qty*unit:''),pick(e,'envelope_id'),pick(e,'business_type'),pick(e,'business_kind'),pick(e,'lifecycle')||pick(s,'event_subtype'),pick(e,'diamond_count'),pick(e,'people_count'),pick(e,'total_spend_coins'),pick(e,'treasure_pool_coins'),pick(e,'promotion_coins'),pick(e,'recipient_count'),pick(e,'unpack_at'),pick(e,'create_at'),pick(e,'sender_user_id'),pick(e,'sender_name'),pick(e,'room_id'),pick(e,'display'),pick(e,'correlation'),pick(pr,'message'),pick(pr,'method'),pick(pr,'payload_fingerprint'),pick(pr,'matched_collector_session_id'),pick(s,'phase'),pick(s,'reason'),pick(s,'attempt'),pick(s,'delay_seconds'),pick(s,'downtime_seconds'),pick(s,'disconnect_count'),pick(sys,'decoded')??pick(s,'decoded'),pick(sys,'common_method'),pick(s,'count','like_count'),pick(s,'total','total_like_count')];}
function downloadCsv(rows,name){const blob=new Blob(['\ufeff'+rows.map(r=>r.map(csvCell).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}),a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}
function exportCurrentView(){const stamp=new Date().toISOString().replace(/[:.]/g,'-');if(lastExportMode==='detail'&&lastExportRecords.length){const rows=[richExportHeaders(),...lastExportRecords.map(richExportRow)];downloadCsv(rows,`TikTokLiveCollector_${currentPage}_detail_${stamp}.csv`);return}const table=document.querySelector('#tablePage table'),trs=[...table.querySelectorAll('tr')].filter(r=>!r.classList.contains('nested'));if(!trs.length){alert(tr('exportEmpty'));return}const rows=trs.map(tr=>[...tr.querySelectorAll('th,td')].map(td=>td.innerText.replaceAll('\n',' ')));downloadCsv(rows,`TikTokLiveCollector_${currentPage}_${subview[currentPage]||'detail'}_${stamp}.csv`)}

let giftCatalogData=null,giftCatalogSearch='',giftCatalogSort='price_desc';
function giftStatusText(s){s=s||{};const state=s.updating?'updating':(s.state||'idle');const label=state==='ok'?tr('giftStatusOk'):state==='warn'?tr('giftStatusWarn'):state==='error'?tr('giftStatusError'):state==='updating'?tr('giftStatusUpdating'):tr('giftStatusIdle');const errClass=state==='error'?'bad':'warn';return `<div><b>${esc(label)}</b> · ${esc(tr('giftLastSuccess'))}: ${esc(s.last_success?formatJST(s.last_success):'—')} · ${esc(tr('giftCacheCount'))}: ${esc(s.cache_count||0)}</div><div class="muted" style="margin-top:5px">${esc(s.catalog_source&&s.catalog_source.startsWith('tiktok')?'TikTok gift index':tr('giftRegion'))}: ${esc(s.catalog_source&&s.catalog_source.startsWith('tiktok')?(s.tiktok_count||s.hint_count||0):(s.region_links||0))}${(!s.catalog_source||!s.catalog_source.startsWith('tiktok'))&&s.region_expected?` / ${esc(s.region_expected)}`:''} · ${esc(tr('giftResolved'))}: ${esc(s.resolved_count||0)} · ${esc(({zh:'日语别名总数（含社区）',en:'Japanese aliases (incl. community)',ja:'日本語名（コミュニティ含む）'})[lang]||'日本語名')}: ${esc(s.ja_total_count||0)} · ${esc(tr('giftVerified'))}: ${esc(s.verified_total||0)} · ${esc(tr('giftPending'))}: ${esc(s.pending_verify||0)} · ${esc(tr('giftUnresolved'))}: ${esc(s.unresolved_count||0)}</div><div class="muted" style="margin-top:4px">+${esc(s.added||0)} · ${esc(tr('giftChanged'))}: ${esc(s.changed||0)} · ${esc(tr('giftRecovered'))}: ${esc(s.unresolved_resolved_this_run||0)} · ${esc(tr('giftConflicts'))}: ${esc(s.conflicts_ignored||0)} · ${esc(tr('giftIdentityRejected'))}: ${esc(s.detail_identity_rejected||0)} · ${esc(tr('giftRejected'))}: ${esc(s.rejected_legacy||0)}</div>${`<div class="muted" style="margin-top:4px">TikTok JP: ${esc(s.ja_locale_matched||0)} · FANATOMY: ${esc(s.ja_matched_count||0)} · Offline: ${esc(s.ja_seed_matched||0)}</div>`}${s.last_error?`<div class="${errClass}" style="margin-top:6px">${esc(s.last_error)}</div>`:''}`;}
function giftCatalogSorted(rows){const numId=x=>{const n=Number(x.gift_id);return Number.isFinite(n)?n:Number.MAX_SAFE_INTEGER},name=(x,k)=>String(x[k]||'').toLocaleLowerCase();const tie=(a,b)=>(Number(b.unit)||0)-(Number(a.unit)||0)||numId(a)-numId(b);rows=[...rows];switch(giftCatalogSort){case'price_asc':rows.sort((a,b)=>(Number(a.unit)||0)-(Number(b.unit)||0)||numId(a)-numId(b));break;case'id_asc':rows.sort((a,b)=>numId(a)-numId(b));break;case'id_desc':rows.sort((a,b)=>numId(b)-numId(a));break;case'ja_asc':rows.sort((a,b)=>name(a,'ja').localeCompare(name(b,'ja'),'ja')||tie(a,b));break;case'en_asc':rows.sort((a,b)=>name(a,'en').localeCompare(name(b,'en'),'en')||tie(a,b));break;case'observed_first':rows.sort((a,b)=>(Number(!!b.observed)-Number(!!a.observed))||tie(a,b));break;case'missing_ja':rows.sort((a,b)=>(Number(!!a.ja)-Number(!!b.ja))||tie(a,b));break;default:rows.sort((a,b)=>tie(a,b));}return rows;}
function renderGiftCatalog(){if(!giftCatalogData)return;const s=giftCatalogData.status||{};document.getElementById('giftCatalogStatus').innerHTML=giftStatusText(s);const q=giftCatalogSearch.toLowerCase();let rows=(giftCatalogData.rows||[]).filter(x=>!q||[x.gift_id,x.ja,x.en,x.source].join(' ').toLowerCase().includes(q));rows=giftCatalogSorted(rows);document.getElementById('giftCatalogCount').textContent=tr('giftRows',{n:rows.length,total:giftCatalogData.count||0});document.getElementById('giftCatalogRows').innerHTML=rows.map(x=>`<tr><td>${giftImageHtml({image:x.image})}</td><td class="jp">${esc(x.ja||'—')}</td><td>${esc(x.en||'—')}</td><td>${esc(x.gift_id||'')}</td><td>${esc(x.unit_known?x.unit:'—')}</td><td>${esc(x.source||'')}</td><td>${x.observed?'✓':''}</td></tr>`).join('');document.getElementById('giftCatalogEmpty').classList.toggle('hidden',rows.length!==0);}
async function refreshGiftCatalog(){try{giftCatalogData=await api('/api/gift_catalog');renderGiftCatalog()}catch(e){document.getElementById('giftCatalogStatus').innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
async function manualGiftCatalogUpdate(){try{await api('/api/gift_catalog/update',{method:'POST'});await refreshGiftCatalog();setTimeout(()=>{if(currentPage==='gift_catalog')refreshGiftCatalog()},1200)}catch(e){alert(e.message)}}
document.getElementById('giftCatalogSearch').addEventListener('input',e=>{giftCatalogSearch=e.target.value.trim();renderGiftCatalog()});document.getElementById('giftCatalogSort').addEventListener('change',e=>{giftCatalogSort=e.target.value||'price_desc';renderGiftCatalog()});

// Member projection: one Collector, one local HTTP server, one independent Chrome popup.
const MEMBER_I={zh:{repeatJoins:'大哥再次入场重新提醒（默认开启）',duplicateJoin:'无消息ID的重复广播合并窗口（秒）',triggerHeading:'投屏触发事件',triggerHint:'默认仅入场显示；其他活动只延长卡片与保留缓存，除非你在下面主动勾选。',triggerJoin:'入场',triggerComment:'评论',triggerEmote:'表情评论',triggerGift:'送礼',triggerLike:'点赞',triggerShare:'分享',triggerFollow:'关注',triggerTreasure:'宝箱相关',repeatTrigger:'评论、礼物、点赞等其他勾选事件允许重复投屏（默认关闭）',repeatCooldown:'其他事件重复投屏最短间隔（秒）',heading:'成员投屏窗口设置',width:'投屏窗口宽度（像素）',height:'投屏窗口高度（像素）',scale:'成员内容缩放（%）',presetSmall:'小窗 420×270',presetDefault:'标准 780×480',presetLarge:'大窗 1100×650',applySize:'应用大小到已打开窗口',sizeHint:'可以直接拖动投屏窗口边缘调整大小；与操作员界面的大小和缩放完全独立。',rememberSize:'记住拖动后尺寸，下次打开沿用',description:'从本页打开独立窗口并拖到第二屏；投屏语言不跟随操作员 UI。',open:'打开透明成员投屏',save:'保存设置',reload:'重新读取',language:'投屏窗口语言',minLevel:'用户等级达到',fanThreshold:'粉丝团等级达到',levelLogic:'等级条件组合',either:'满足任一',both:'必须全部满足',duration:'卡片显示秒数',maxCards:'同时显示最多人数',enableFan:'启用粉丝团等级门槛',historyLevel:'当前等级未知时允许历史等级补判（标明历史值）',previous:'显示上次被记录时间（非离房时间）',stats:'显示上次场次评论、礼物和宝箱记录数',userLvl:'显示用户等级',fanLvl:'显示粉丝团等级',first:'显示触发事件及时间',unknown:'历史未记录时保留留白',onlyJoin:'仅进房事件触发（默认也允许其他首次活动）',refresh:'后续活动延长显示时间',safety:'只读投屏。按稳定平台 ID 识别；不会把历史重复归档。'},en:{repeatJoins:'Alert again when a notable viewer re-enters (on by default)',duplicateJoin:'Duplicate join broadcast window without message ID (seconds)',triggerHeading:'Events that trigger the member display',triggerHint:'Default: joins only. Other activity merely extends visible cards and keeps cache warm unless enabled below.',triggerJoin:'Join',triggerComment:'Comment',triggerEmote:'Emote comment',triggerGift:'Gift',triggerLike:'Like',triggerShare:'Share',triggerFollow:'Follow',triggerTreasure:'Treasure',repeatTrigger:'Repeat alerts for non-entry events (off by default)',repeatCooldown:'Cooldown for non-entry events (seconds)',heading:'Member display settings',width:'Popup width (px)',height:'Popup height (px)',scale:'Member text scale (%)',presetSmall:'Small 420×270',presetDefault:'Standard 780×480',presetLarge:'Large 1100×650',applySize:'Apply size to open window',sizeHint:'Resize by dragging the popup borders. Size and text scale are separate from the operator UI.',rememberSize:'Remember manually resized window',description:'Open a separate popup here and drag it to another screen; language is independent.',open:'Open transparent member window',save:'Save settings',reload:'Reload',language:'Display language',minLevel:'Minimum user level',fanThreshold:'Minimum fan club level',levelLogic:'Level rule',either:'Either threshold',both:'Both thresholds',duration:'Card duration (seconds)',maxCards:'Maximum simultaneous cards',enableFan:'Enable fan-club threshold',historyLevel:'Use clearly labeled historical level if current level is unknown',previous:'Show last recorded visit (not departure)',stats:'Show previous comments, gifts and boxes',userLvl:'Show user level',fanLvl:'Show fan level',first:'Show triggering event and time',unknown:'Indicate missing history as unknown',onlyJoin:'Trigger only on join events',refresh:'Extend on later identifiable activity',safety:'Read-only. Uses stable platform IDs; no historical copies are archived.'},ja:{repeatJoins:'注目ユーザーが再入室したら再通知（初期設定ON）',duplicateJoin:'メッセージID不明時の重複入室通知をまとめる時間（秒）',triggerHeading:'メンバー画面への表示を開始するイベント',triggerHint:'初期設定は入室のみ。ほかの活動は有効化しない限り表示を開始せず、表示中カードの延長とキャッシュ維持のみ行います。',triggerJoin:'入室',triggerComment:'コメント',triggerEmote:'絵文字コメント',triggerGift:'ギフト',triggerLike:'いいね',triggerShare:'シェア',triggerFollow:'フォロー',triggerTreasure:'宝箱関連',repeatTrigger:'入室以外のイベントの繰り返し通知（初期設定OFF）',repeatCooldown:'入室以外の通知間隔（秒）',heading:'メンバー向け表示の設定',width:'投影ウィンドウの幅（px）',height:'投影ウィンドウの高さ（px）',scale:'メンバー向け表示倍率（%）',presetSmall:'小 420×270',presetDefault:'標準 780×480',presetLarge:'大 1100×650',applySize:'開いているウィンドウにサイズを適用',sizeHint:'ウィンドウの縁をドラッグしてサイズを変更できます。運営画面とは独立です。',rememberSize:'手動で変更したサイズを記憶する',description:'この画面から別ウィンドウを開き、別モニターへ移動できます。言語は運営画面と独立です。',open:'透過メンバー画面を開く',save:'設定を保存',reload:'再読込',language:'表示言語',minLevel:'ユーザーレベル下限',fanThreshold:'ファンレベル下限',levelLogic:'レベル条件',either:'いずれかを満たす',both:'両方必要',duration:'表示秒数',maxCards:'同時表示人数',enableFan:'ファンレベル条件を有効化',historyLevel:'現在レベル不明時、過去レベルで判定（過去値と表示）',previous:'前回記録された時刻（退出時刻ではない）',stats:'前回のコメント・ギフト・宝箱の記録数',userLvl:'ユーザーレベルを表示',fanLvl:'ファンレベルを表示',first:'表示のきっかけとなったイベントと時刻を表示',unknown:'履歴がない場合は未記録と表示',onlyJoin:'入室イベントのみで表示',refresh:'次の活動で表示時間を延長',safety:'読み取り専用。プラットフォームの安定 ID を使用し、過去データを再保存しません。'}};
const MEMBER_EXTRA={
 zh:{vipHeading:'重点来访分类与查询规则',vipHint:'先优先查询已导入历史，完成分类后再上成员屏。首次记录不代表真实首次来访。',longDays:'久未回访：距离上次多少天',frequentWindow:'常客统计窗口（天）',frequentMin:'常客最低历史场次数',historyTimeout:'历史查询超时（秒）',historyFail:'历史查询失败时',failSuppress:'不投屏（默认）',failShow:'提示历史不可用',catUnrecorded:'投屏：历史库首次记录',catLong:'投屏：久未回访',catFrequent:'投屏：经常来的常客',catReturning:'投屏：普通回访',showCategory:'显示回访分类标签',showFrequency:'显示历史场次数及最近活跃场次',showLastComment:'显示上次可查的评论'},
 en:{vipHeading:'VIP visit classification & history lookup',vipHint:'Query imported history before showing a complete member card. First recorded is not necessarily first-ever visit.',longDays:'Long absence after (days)',frequentWindow:'Frequent visitor window (days)',frequentMin:'Minimum past sessions for frequent visitor',historyTimeout:'History query timeout (seconds)',historyFail:'If history query fails',failSuppress:'Do not display (default)',failShow:'Display history unavailable',catUnrecorded:'Show: first recorded in DB',catLong:'Show: long-absent return',catFrequent:'Show: frequent visitor',catReturning:'Show: ordinary return',showCategory:'Show visitor category',showFrequency:'Show historical sessions and recent activity',showLastComment:'Show latest available historical comment'},
 ja:{vipHeading:'注目来訪者の判定と履歴照会',vipHint:'履歴照会と分類が完了してから投影します。初記録は実際の初来訪とは限りません。',longDays:'久しぶりの来訪：何日ぶりから',frequentWindow:'常連の判定期間（日）',frequentMin:'常連の最低過去配信回数',historyTimeout:'履歴照会の制限時間（秒）',historyFail:'履歴照会失敗時',failSuppress:'表示しない（初期設定）',failShow:'履歴取得不可と表示',catUnrecorded:'表示：履歴DBで初記録',catLong:'表示：久しぶりの来訪',catFrequent:'表示：常連',catReturning:'表示：通常の再訪',showCategory:'来訪区分を表示',showFrequency:'過去の配信回数と最近の参加回数を表示',showLastComment:'履歴にある直近のコメントを表示'}
};
const MEMBER_OPACITY_I18N={
zh:{opacityHeading:'透明投屏：背景与文字独立设置',opacityHint:'原生透明窗口可直接透视到桌面。背景设为 0%，文字设为 100%，就只留下清楚的提醒内容。',idleWindowOpacity:'空闲时：整个窗口可见度（%）',activeWindowOpacity:'出现提醒时：整个窗口可见度（%）',idleBackgroundOpacity:'空闲时：背景可见度（%）',activeBackgroundOpacity:'有提醒时：卡片背景可见度（%）',idleContentOpacity:'空闲时：文字可见度（%）',activeContentOpacity:'有提醒时：名字和文字可见度（%）',opacityNote:'背景为 0% 时完全透明，文字仍能保持 100% 不透明。投屏设置在本页调整。'},
en:{opacityHeading:'Native transparent display · Background and content',opacityHint:'True native transparency. Set the background to 0% and text to 100% to show only alert content over the desktop.',idleWindowOpacity:'Idle: entire window visibility (%)',activeWindowOpacity:'Active: entire window visibility (%)',idleBackgroundOpacity:'Idle: background visibility (%)',activeBackgroundOpacity:'Active: card background visibility (%)',idleContentOpacity:'Idle: text visibility (%)',activeContentOpacity:'Active: name and text visibility (%)',opacityNote:'At 0% background, the desktop remains visible while text can stay fully opaque.'},
ja:{opacityHeading:'透過ウィンドウ：背景と文字を別々に調整',opacityHint:'Windows ネイティブの透明ウィンドウです。背景0%・文字100%なら、背後の画面を透かしたままお知らせだけ表示します。',idleWindowOpacity:'待機中：ウィンドウ全体の表示率（%）',activeWindowOpacity:'通知中：ウィンドウ全体の表示率（%）',idleBackgroundOpacity:'待機中：背景の表示率（%）',activeBackgroundOpacity:'通知中：カード背景の表示率（%）',idleContentOpacity:'待機中：文字の表示率（%）',activeContentOpacity:'通知中：名前・文字の表示率（%）',opacityNote:'背景0%でも文字は100%でくっきり表示できます。'}};
const MEMBER_TEST_I18N={
 zh:{testHeading:'成员窗口 · 模拟投屏测试',testHint:'无需直播或真人入场。只在两个浏览器窗口之间模拟，不修改采集、统计或历史数据库；测试可使用尚未保存的设置。',testScenario:'模拟历史场景',testUnrecorded:'历史库首次记录',testHistorical:'仅历史等级达标',testLong:'久未回访',testFrequent:'经常来的常客',testReturning:'普通回访',testPartial:'历史信息不完整',testUnavailable:'模拟查库失败',testKind:'模拟触发事件',testName:'模拟昵称',testLevel:'模拟用户等级（留空=未知）',testFan:'模拟粉丝等级（留空=未知）',testJoinCount:'模拟本场第几次入场',testHold:'持续显示测试卡，方便调整窗口大小、语言和布局',testRules:'按当前条件测试投屏',testForce:'强制预览外观（忽略筛选门槛）',testClear:'清除模拟卡片',testReady:'模拟不会产生真实入场或写入数据库。'},
 en:{testHeading:'Member screen · Preview and test',testHint:'No real visitor or live stream needed. The preview travels only between these browser windows, never entering capture, statistics or SQLite; unsaved settings can be tested.',testScenario:'Sample historical scenario',testUnrecorded:'First recorded in DB',testHistorical:'Historical level only',testLong:'Long-absent return',testFrequent:'Frequent visitor',testReturning:'Ordinary return',testPartial:'Incomplete history',testUnavailable:'History lookup failure',testKind:'Simulated trigger',testName:'Test nickname',testLevel:'User level (blank = unknown)',testFan:'Fan level (blank = unknown)',testJoinCount:'Entry number this session',testHold:'Keep test card on-screen while adjusting size, language and layout',testRules:'Test using current rules',testForce:'Force visual preview (ignore filters)',testClear:'Clear preview',testReady:'Preview creates no actual entry or database rows.'},
 ja:{testHeading:'メンバー画面 · テスト表示',testHint:'配信中でなくても確認できます。シミュレーションはブラウザ間のみで行い、収集・集計・履歴DBには書き込みません。未保存の設定もプレビューできます。',testScenario:'履歴のテストケース',testUnrecorded:'履歴DBで初記録',testHistorical:'過去レベルのみ条件達成',testLong:'久しぶりの来訪',testFrequent:'常連',testReturning:'通常の再訪',testPartial:'履歴が不完全',testUnavailable:'履歴検索エラー',testKind:'シミュレーションイベント',testName:'テスト名',testLevel:'ユーザーレベル（空欄=不明）',testFan:'ファンレベル（空欄=不明）',testJoinCount:'今回何回目の入室',testHold:'サイズ・言語・配置調整中はテスト表示を維持する',testRules:'現在の条件で表示テスト',testForce:'外観だけ強制プレビュー',testClear:'プレビューを消す',testReady:'テストで実際の入室やDB記録は発生しません。'}
};
for(const locale of ['zh','en','ja'])Object.assign(MEMBER_EXTRA[locale],MEMBER_TEST_I18N[locale]);
for(const locale of ['zh','en','ja'])Object.assign(MEMBER_EXTRA[locale],MEMBER_OPACITY_I18N[locale]);
const MEMBER_SCROLL_I18N={
 zh:{durationRulesTitle:'不同等级，停留不同秒数',durationRulesHelp:'从高等级往下判断。符合哪一档，就显示相应秒数；没有匹配的档次使用普通停留时间。',addRule:'+ 再加一档等级',displayTheme:'卡片外观',themeStudio:'演播室 · 深色柔和',themeMinimal:'极简 · 清爽灰白',themeNeon:'流光 · 紫色强调',testRepeat:'▶ 模拟同一人连续入场、评论、送礼与点赞',scrollDirection:'提醒怎样滚动',scrollUp:'新提醒从下方滑入，旧提醒向上移动',scrollDown:'新提醒从上方滑入，旧提醒向下移动',scrollSpeed:'滚动动画用时（毫秒，越小越快）',scrollGap:'提醒卡片间距（像素）',scrollNote:'提醒自动滚动，不需要手动翻页。多人同时进入会排队，直到各自显示够时间。',testScroll:'▶ 模拟6位观众连续入场（测试滚动）'},
 ja:{durationRulesTitle:'レベル別の表示秒数',durationRulesHelp:'高いレベルから判定し、該当する秒数だけ表示。該当しない場合は基本の表示秒数を使用します。',addRule:'+ レベルを追加',displayTheme:'カードデザイン',themeStudio:'スタジオ · 落ち着いたダーク',themeMinimal:'ミニマル · グレー',themeNeon:'アクセント · パープル',testRepeat:'▶ 同じ視聴者の入室・コメント・ギフト・いいねを再現',scrollDirection:'通知の流れる方向',scrollUp:'下から滑り込み、既存カードは上に移動',scrollDown:'上から滑り込み、既存カードは下に移動',scrollSpeed:'スクロールの動作時間（ミリ秒）',scrollGap:'カード間の余白（ピクセル）',scrollNote:'自動で流れます。手動スクロールは不要です。通知が重なった場合は順番に表示します。',testScroll:'▶ 6人の連続入室でスクロールを試す'},
 en:{durationRulesTitle:'Display time by viewer level',durationRulesHelp:'Highest matching level rule wins. Other eligible viewers use the standard duration.',addRule:'+ Add level rule',displayTheme:'Card appearance',themeStudio:'Studio · subtle dark',themeMinimal:'Minimal · gray',themeNeon:'Accent · purple',testRepeat:'▶ Simulate one viewer entering and interacting repeatedly',scrollDirection:'Direction of new alerts',scrollUp:'Slide from below; earlier cards move up',scrollDown:'Slide from above; earlier cards move down',scrollSpeed:'Scroll animation duration (ms)',scrollGap:'Gap between alerts (px)',scrollNote:'Alerts scroll automatically. Bursts queue; nobody needs to scroll or click.',testScroll:'▶ Simulate 6 arrivals to test scrolling'}
};
for(const locale of ['zh','ja','en'])Object.assign(MEMBER_EXTRA[locale],MEMBER_SCROLL_I18N[locale]);
Object.assign(MEMBER_EXTRA.zh,{geometryGroup:'窗口大小与缩放',typeGroup:'卡片文字与排版',rulesGroup:'入场条件与滚动'});
Object.assign(MEMBER_EXTRA.ja,{geometryGroup:'ウィンドウサイズと拡大率',typeGroup:'カードの文字とレイアウト',rulesGroup:'通知条件とスクロール'});
Object.assign(MEMBER_EXTRA.en,{geometryGroup:'Window size and scale',typeGroup:'Card text and layout',rulesGroup:'Alert rules and scrolling'});
Object.assign(MEMBER_EXTRA.zh,{conciseMode:'成员速读（取消勾选可显示详细时间和历史）',heldSample:'固定长昵称测试卡',stackSample:'看多人连续入场'});
Object.assign(MEMBER_EXTRA.ja,{conciseMode:'簡潔表示（オフで日時と履歴の詳細を表示）',heldSample:'長い名前のカードを固定',stackSample:'連続入室をテスト'});
Object.assign(MEMBER_EXTRA.en,{conciseMode:'Compact alerts (turn off for times and history details)',heldSample:'Pin a long-name sample',stackSample:'Test consecutive arrivals'});
Object.assign(MEMBER_EXTRA.zh,{"contentTitle": "卡片显示什么", "currentTitle": "身份与本场活动", "pastTitle": "这位观众的历史", "filterTitle": "谁会触发提醒", "motionTitle": "停留时间与滚动", "displayTitle": "窗口、字体与透明度", "simulationTitle": "模拟情景与规则测试", "conciseMode": "精简触发文案", "showFrequency": "来访频率（近 N 天场数、累计场数）", "interactionSessions": "近 N 天有评论、有送礼的场数", "earliest": "最早留下记录的日期", "showLastComment": "最近一条已记录留言及日期", "lineHelp": "换行也占一行。正文优先显示本次触发和来访频率。", "testHint": "用模拟资料测试原生投屏；测试不会写入采集或提醒历史。"});
Object.assign(MEMBER_EXTRA.ja,{"contentTitle": "カードの表示内容", "currentTitle": "視聴者と今回の反応", "pastTitle": "この視聴者の履歴", "filterTitle": "通知の対象と条件", "motionTitle": "表示時間とスクロール", "displayTitle": "ウィンドウ・文字・透明度", "simulationTitle": "シナリオと条件のテスト", "conciseMode": "通知文を短くする", "showFrequency": "来訪頻度（直近と累計の配信数）", "interactionSessions": "直近のコメント・ギフトがあった配信数", "earliest": "最も古い記録の日付", "showLastComment": "直近のコメントと日付", "lineHelp": "折り返しも1行として数えます。通知と来訪頻度を優先します。", "testHint": "サンプルでメンバー画面を確認します。履歴には保存しません。"});
Object.assign(MEMBER_EXTRA.en,{"contentTitle": "Card content", "currentTitle": "Identity and current activity", "pastTitle": "Viewer history", "filterTitle": "Eligibility and triggers", "motionTitle": "Timing and scrolling", "displayTitle": "Window, text and opacity", "simulationTitle": "Scenario and rule tests", "conciseMode": "Use short event wording", "showFrequency": "Visit frequency (recent and lifetime streams)", "interactionSessions": "Streams with comments or gifts in the recent period", "earliest": "Earliest recorded date", "showLastComment": "Latest recorded comment and date", "lineHelp": "Wrapped lines count toward this limit. Event and visit frequency come first.", "testHint": "Test the native overlay with sample viewers. Tests do not enter the archive or alert history."});
Object.assign(MEMBER_EXTRA.zh,{copySample:'文案示例 · 模拟观众（完整文字）',previous:'上次记录时间',unknown:'提示历史覆盖不完整',first:'本次触发行为（详写时附时间）'});
Object.assign(MEMBER_EXTRA.ja,{copySample:'文例 · サンプル視聴者（全文）',previous:'前回の記録日時',unknown:'記録に抜けがある場合の注記',first:'通知のきっかけ（詳細表示では時刻も表示）'});
Object.assign(MEMBER_EXTRA.en,{copySample:'Sample viewer · full card text',previous:'Last recorded time',unknown:'Incomplete-history note',first:'Trigger event (with time in detailed wording)'});
function memberLocalize(){document.querySelectorAll('[data-member-i18n]').forEach(e=>e.textContent=(MEMBER_EXTRA[lang]||MEMBER_EXTRA.zh)[e.dataset.memberI18n]||(MEMBER_I[lang]||MEMBER_I.zh)[e.dataset.memberI18n]||e.dataset.memberI18n)}
MEMBER_I.zh.textPlateOpacity='文字后面的深色底条（%）';
MEMBER_I.en.textPlateOpacity='Dark backing behind text (%)';
MEMBER_I.ja.textPlateOpacity='文字の背後の暗色帯（%）';
MEMBER_I.zh.presetReadable='清晰紧凑 780×300（推荐）';
MEMBER_I.en.presetReadable='Readable compact 780×300 (recommended)';
MEMBER_I.ja.presetReadable='見やすいコンパクト 780×300（おすすめ）';
MEMBER_I.zh.opacityNote='窗口其他地方保持透明。文字底条只贴在文字后面，可单独关闭。';
MEMBER_I.en.opacityNote='The rest of the window remains clear. Only text receives a slim backing; it can be turned off.';
MEMBER_I.ja.opacityNote='それ以外の部分は透過。文字の背後にだけ暗色帯を敷き、個別にオフにできます。';
for(const [key,label] of Object.entries({zh:'早期有送礼的日期（已确认身份）',ja:'過去にギフトを贈った日',en:'Earlier confirmed gift date'})) MEMBER_EXTRA[key].mcaActivity=label;
Object.assign(MEMBER_EXTRA.ja,{mcaObject:'以前ギフトを贈った相手と企画',recentFrequency:'最近の参加回数',totalFrequency:'通算の参加回数'});Object.assign(MEMBER_EXTRA.zh,{mcaObject:'最近一次可确认的玩法与送礼对象',recentFrequency:'频率：近期场数',totalFrequency:'频率：累计场数'});Object.assign(MEMBER_EXTRA.en,{mcaObject:'Previous gift recipient and game',recentFrequency:'Recent stream count',totalFrequency:'Lifetime stream count'});
const MEMBER_FIELDS={show_mca_object:'memberMcaObject',show_recent_frequency:'memberRecentFrequency',show_total_frequency:'memberTotalFrequency',show_mca_activity:'memberMcaActivity',show_interaction_sessions:'memberInteractionSessions',show_first_observed:'memberEarliest',concise_alerts:'memberConcise',resize_mode:'memberResizeMode',card_extra_height:'memberCardExtraHeight',card_body_lines:'memberCardBodyLines',card_name_lines:'memberCardNameLines',name_font_size:'memberNameFontSize',name_color:'memberNameColor',meta_font_size:'memberMetaFontSize',meta_color:'memberMetaColor',body_font_size:'memberBodyFontSize',body_color:'memberBodyColor',text_style:'memberTextStyle',member_theme:'memberTheme',scroll_direction:'memberScrollDirection',scroll_animation_ms:'memberScrollSpeed',scroll_gap_px:'memberScrollGap',idle_background_opacity:'memberIdleBgOpacity',idle_content_opacity:'memberIdleContentOpacity',active_background_opacity:'memberActiveBgOpacity',active_content_opacity:'memberActiveContentOpacity',text_plate_opacity:'memberTextPlateOpacity',window_width:'memberWindowWidth',window_height:'memberWindowHeight',display_scale:'memberDisplayScale',remember_window_size:'memberRememberSize',language:'memberLang',min_user_level:'memberMinLevel',enable_fan_level:'memberFanEnabled',min_fan_level:'memberMinFan',level_logic:'memberLogic',use_historical_level:'memberHistoryLevel',show_previous_time:'memberPrev',show_previous_stats:'memberStats',show_user_level:'memberUL',show_fan_level:'memberFL',show_first_event:'memberFirst',show_unknown_history:'memberUnknown',repeat_joins:'memberRepeatJoins',duplicate_join_seconds:'memberDuplicateJoin',repeat_on_trigger:'memberRepeatTrigger',repeat_cooldown_seconds:'memberRepeatCooldown',duration_seconds:'memberDuration',max_cards:'memberMaxCards',refresh_on_activity:'memberActivity',long_absence_days:'memberLongDays',frequent_window_days:'memberFrequentWindow',frequent_min_sessions:'memberFrequentMin',history_timeout_seconds:'memberHistoryTimeout',history_failure_mode:'memberHistoryFail',category_unrecorded:'memberCatUnrecorded',category_long_absence:'memberCatLong',category_frequent:'memberCatFrequent',category_returning:'memberCatReturning',show_category:'memberShowCategory',show_frequency:'memberShowFrequency',show_last_comment:'memberShowLastComment'};
let memberSettingsLoaded=false,memberSettingsLoading=false,memberSavedSnapshot={},memberSaveTimer=null,memberSaveChain=Promise.resolve();
async function loadMemberSettings(){
 if(memberSettingsLoading)return;
 memberSettingsLoading=true;
 const n=document.getElementById('memberNotice');
 const controls=[...Object.values(MEMBER_FIELDS).map(id=>document.getElementById(id)),...document.querySelectorAll('[data-member-trigger]')].filter(Boolean);
 controls.forEach(el=>el.disabled=true);
 try{const d=await api('/api/member/settings');
 for(const [key,id] of Object.entries(MEMBER_FIELDS)){const el=document.getElementById(id);if(!el)continue;if(el.type==='checkbox')el.checked=!!d[key];else {el.value=d[key];if(el.type==='range'&&el.nextElementSibling?.tagName==='OUTPUT')el.nextElementSibling.textContent=el.value+'%'}}
 document.querySelectorAll('[data-member-trigger]').forEach(el=>{el.checked=(d.trigger_kinds||['join']).includes(el.dataset.memberTrigger)});
 renderMemberDurationRules(d.duration_rules||[]);memberSavedSnapshot=currentMemberFormSettings();memberSettingsLoaded=true;void refreshMemberCopy();
 n.textContent='设置已读取；修改后自动保存并即时应用。';
 }catch(e){n.textContent=e.message}finally{memberSettingsLoading=false;controls.forEach(el=>el.disabled=false)}
}
let memberCopyRequest=0;
async function refreshMemberCopy(){
 const version=++memberCopyRequest;
 if(!document.getElementById('memberCopySample').open)return;
 const host=document.getElementById('memberCopyText');
 try{
  const sample=await api('/api/member/content-example');
  if(version===memberCopyRequest)host.textContent=[sample.name,...sample.tags,...sample.lines].join('\n');
 }catch(e){if(version===memberCopyRequest)host.textContent=e.message}
}
document.getElementById('memberCopySample')?.addEventListener('toggle',refreshMemberCopy);
function memberIssues(){
 const issues=new Map();
 const check=(key,el,label,duplicate=false)=>{
   if(!el || el.type!=='number')return;
   const invalid=el.value==='' || !el.checkValidity() || duplicate;
   el.setAttribute('aria-invalid',String(invalid));
   if(invalid)issues.set(key,label+' · '+(duplicate?'Lv 重复':el.min+'–'+el.max));
 };
 for(const [key,id] of Object.entries(MEMBER_FIELDS)){
   const el=document.getElementById(id);
   if(el?.type==='number')check(key,el,el.closest('label')?.textContent.trim()||id);
 }
 const levels=new Set();
 [...document.querySelectorAll('#memberDurationRules .durationRule')].forEach((row,i)=>{
   const level=row.querySelector('.ruleLevel'),sec=row.querySelector('.ruleSeconds');
   check('duration_rules',level,'Lv #'+(i+1),levels.has(level.value));
   check('duration_rules',sec,'Lv '+level.value+' · '+previewWords('停留秒数','seconds','表示秒数'));
   levels.add(level.value);
 });
 return issues;
}
function scheduleMemberSave(){
 if(!memberSettingsLoaded||memberSettingsLoading)return;
 clearTimeout(memberSaveTimer);
 const n=document.getElementById('memberNotice');

 n.textContent='正在应用…';
 memberSaveTimer=setTimeout(()=>saveMemberSettings().catch(()=>{}),180);
}

function readMemberDurationRules(){
 return [...document.querySelectorAll('#memberDurationRules .durationRule')].map(row=>({
   level:Number(row.querySelector('.ruleLevel').value),seconds:Number(row.querySelector('.ruleSeconds').value)
 })).filter(v=>Number.isFinite(v.level)&&Number.isFinite(v.seconds));
}
function renderMemberDurationRules(rows){
 const host=document.getElementById('memberDurationRules');host.textContent='';
 for(const x of rows)addMemberDurationRule(x.level,x.seconds);
}
function addMemberDurationRule(level=null,seconds=15){
 const host=document.getElementById('memberDurationRules');if(host.children.length>=8)return;
 if(level===null){const taken=new Set(readMemberDurationRules().map(x=>x.level));level=30;while(taken.has(level)&&level>0)level--;if(taken.has(level)){level=0;while(taken.has(level)&&level<100)level++;}if(taken.has(level))return;}
 const row=document.createElement('div');row.className='durationRule';row.style.cssText='display:flex;align-items:center;gap:8px;flex-wrap:wrap';
 const l=document.createElement('input');l.type='number';l.min=0;l.max=100;l.className='ruleLevel';l.value=level;l.style.width='82px';
 const sec=document.createElement('input');sec.type='number';sec.min=2;sec.max=120;sec.className='ruleSeconds';sec.value=seconds;sec.style.width='80px';
 const text1=document.createElement('span'),text2=document.createElement('span');
 text1.textContent='Lv ≥';text2.textContent=(lang==='ja'?'秒表示':lang==='en'?'seconds on screen':'秒');
 const remove=document.createElement('button');remove.type='button';remove.textContent='×';remove.title='Remove';remove.onclick=()=>{row.remove();scheduleMemberSave()};
 row.append(text1,l,sec,text2,remove);host.append(row);scheduleMemberSave();
}
function currentMemberFormSettings(){const body={};for(const [key,id] of Object.entries(MEMBER_FIELDS)){const el=document.getElementById(id);if(!el)continue;body[key]=el.type==='checkbox'?el.checked:(el.type==='number'||el.type==='range')?Number(el.value):el.value}body.trigger_kinds=[...document.querySelectorAll('[data-member-trigger]:checked')].map(el=>el.dataset.memberTrigger);body.duration_rules=readMemberDurationRules();return body}
async function saveMemberSettings(){
 clearTimeout(memberSaveTimer);
 const run=async()=>{
  if(!memberSettingsLoaded)throw new Error('设置尚未读取');
  const issues=memberIssues();
  const body=currentMemberFormSettings(),patch={};
  for(const [k,v] of Object.entries(body))if(!issues.has(k) && JSON.stringify(v)!==JSON.stringify(memberSavedSnapshot[k]))patch[k]=v;
  const n=document.getElementById('memberNotice');
  const warning=issues.size?previewWords('未保存的字段：','Unsaved fields: ','未保存の項目：')+[...issues.values()].join(' / '):'';
  if(!Object.keys(patch).length){if(warning)n.textContent=warning;return}
  try{await api('/api/member/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(patch)});
   Object.assign(memberSavedSnapshot,patch);void refreshMemberCopy();n.textContent=warning||'已保存并应用 · '+new Date().toLocaleTimeString();
  }catch(e){n.textContent='保存失败（可点击保存设置重试）：'+e.message;throw e}
 };
 memberSaveChain=memberSaveChain.catch(()=>{}).then(run);return memberSaveChain;
}

let memberPreviewActive=false,memberPreviewForce=false,memberPreviewRefreshTimer=null;
function memberDimension(id,min,max,defaultValue){const x=Number(document.getElementById(id)?.value);return Number.isFinite(x)?Math.max(min,Math.min(max,Math.round(x))):defaultValue}
function setMemberSize(width,height){document.getElementById('memberWindowWidth').value=width;document.getElementById('memberWindowHeight').value=height;memberSavedSnapshot.window_width=-1;memberSavedSnapshot.window_height=-1;scheduleMemberSave()}
async function setMemberReadablePreset(){
 setMemberSize(780,300);
 document.getElementById('memberDisplayScale').value=100;
 document.getElementById('memberActiveBgOpacity').value=94;
 document.getElementById('memberActiveBgOpacity').nextElementSibling.textContent='94%';
 document.getElementById('memberTheme').value='studio';
 document.getElementById('memberActiveContentOpacity').value=100;
 document.getElementById('memberActiveContentOpacity').nextElementSibling.textContent='100%';
 document.getElementById('memberTextPlateOpacity').value=82;
 document.getElementById('memberTextPlateOpacity').nextElementSibling.textContent='82%';
 await applyMemberSize();
}
function previewWords(zh,en,ja){return lang==='ja'?ja:lang==='en'?en:zh}
async function applyMemberSize(){
 const width=memberDimension('memberWindowWidth',320,4096,780),height=memberDimension('memberWindowHeight',220,4096,480);
 setMemberSize(width,height);await saveMemberSettings();
 const n=document.getElementById('memberNotice');n.textContent=previewWords('尺寸已保存。打开的投屏窗口会自动更新。','Size saved; the member window updates automatically.','サイズを保存しました。投屏画面に自動反映します。');
}
async function openMemberWindow(saveOnOpen=true){
 const note=document.getElementById('memberNotice');
 note.textContent=previewWords('正在启动原生透明窗口…','Opening native transparent display…','透過ウィンドウを起動しています…');
 try{
   if(saveOnOpen)await saveMemberSettings();
   const launched=await api('/api/member/native/open',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
   if(!launched.ok)throw Error(launched.reason||'启动失败');
   for(let i=0;i<35;i++){
     const st=await api('/api/member/native/status');
     if(st.ready){
       const f=st.feed||{};
       note.textContent=previewWords('透明成员屏已打开，提醒功能运行中。','Member display is open and receiving alerts.','メンバー画面を表示しました。通知機能は稼働中です。')+
        ` · ${previewWords('已收到事件','Events received','受信イベント')} ${f.events||0}`;
       return true;
     }
     if(!st.running)throw Error(st.error||`窗口进程退出 (${st.exit_code})`);
     await new Promise(r=>setTimeout(r,250));
   }
   throw Error('窗口启动超时；请查看 logs/member_native_process_端口号.log');
 }catch(e){note.textContent=previewWords('打开投屏失败：','Display failed: ','表示失敗：')+e.message;return false;}
}
async function toggleMemberPositioning(show){
 const note=document.getElementById('memberNotice');
 try{
   if(show){
     const st=await api('/api/member/native/status');
     if(!st.ready && !await openMemberWindow())throw Error('透明成员窗口尚未打开');
   }
   const result=await api('/api/member/native/positioning',{
     method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:!!show})
   });
   if(!result.ok)throw Error(result.reason||'切换定位框失败');
   note.textContent=show?
    previewWords('定位框已显示。拖动框内移动，拖动边缘调整大小；设置好后点“隐藏定位框”。',
      'Positioning frame visible. Drag inside to move or drag edges to resize; then hide the frame.',
      '位置調整枠を表示しました。内側をドラッグで移動、端をドラッグでサイズ変更。完了後に枠を隠してください。'):
    previewWords('定位框已隐藏。没有提醒时窗口恢复透明。',
      'Positioning frame hidden. Empty display is transparent.',
      '位置調整枠を隠しました。通知がないときは透明に戻ります。');
   await pollMemberFeedStatus();
 }catch(e){note.textContent=previewWords('定位框操作失败：','Positioning frame error: ','位置調整エラー：')+e.message;}
}
async function closeMemberWindow(){
 memberPreviewActive=false;
 try{await api('/api/member/native/close',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  document.getElementById('memberNotice').textContent=previewWords('投屏窗口已关闭。','Member window closed.','画面を閉じました。');}
 catch(e){document.getElementById('memberNotice').textContent=e.message;}
}
function memberPreviewPayload(force){
 const get=id=>document.getElementById(id);
 const numberOrNull=id=>get(id).value.trim()===''?null:Number(get(id).value);
 const settings=currentMemberFormSettings();
 for(const key of memberIssues().keys())settings[key]=memberSavedSnapshot[key];
 return {force,settings,scenario:get('memberTestScenario').value,
  kind:get('memberTestKind').value,nickname:get('memberTestName').value.slice(0,80),
  level:numberOrNull('memberTestLevel'),fan:numberOrNull('memberTestFan'),
  joinCount:memberDimension('memberTestJoinCount',1,999,1),hold:get('memberTestHold').checked};
}
async function memberPreviewSend(payload){
 const note=document.getElementById('memberTestNotice');
 try{
   // Preview sends DIRECTLY to the native process's shared frame. No hidden
   // Chrome iframe, postMessage handshake, or second server is involved.
   const st=await api('/api/member/native/status');
   if(!st.ready){if(!await openMemberWindow(false))throw Error('透明投屏尚未就绪');}
   const result=await api('/api/member/native/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
   const reasons={trigger_disabled:'该事件类型没有启用投屏',level_below_threshold:'等级未达到投屏门槛',category_disabled:'该回访类型已关闭投屏',history_suppressed:'设置了历史失败时不投屏',scroll_sequence:'正在连续模拟六位观众',repeat_sequence:'正在模拟同一观众的连续活动',rules_passed:'符合当前投屏条件',forced_visual_preview:'已发送外观测试'};
   note.textContent=previewWords(result.shown?'投屏测试已发送：':'未投屏：',result.shown?'Test sent: ':'Not shown: ',result.shown?'テストを表示：':'非表示：')+(reasons[result.reason]||result.reason||'');
 }catch(e){note.textContent=previewWords('测试失败：','Preview failed: ','テスト失敗：')+e.message;}
 document.getElementById('styleSampleStatus').textContent=note.textContent;
}
function styleSample(mode){
 memberPreviewActive=false;clearTimeout(memberPreviewRefreshTimer);
 const sample={...memberPreviewPayload(true),replace_test_cards:true};
 if(mode==='held'){
   Object.assign(sample,{kind:'join',scenario:'long_absence',nickname:'春風「Alex」🍓 👩🏽‍💻 🇯🇵',level:40,joinCount:1,hold:true});
 }else{Object.assign(sample,{mode:'scroll_sequence',quick:true,hold:false})}
 return memberPreviewSend(sample);
}
function sendMemberPreview(force=false){
 memberPreviewActive=true;memberPreviewForce=force;
 void memberPreviewSend(memberPreviewPayload(force));
}
function sendMemberScrollTest(){
 memberPreviewActive=false;clearTimeout(memberPreviewRefreshTimer);
 void memberPreviewSend({...memberPreviewPayload(true),mode:'scroll_sequence',quick:true});
}
function sendMemberRepeatTest(){
 memberPreviewActive=false;clearTimeout(memberPreviewRefreshTimer);
 void memberPreviewSend({...memberPreviewPayload(true),mode:'repeat_sequence',quick:true});
}
async function clearMemberPreview(){
 memberPreviewActive=false;clearTimeout(memberPreviewRefreshTimer);
 try{await api('/api/member/native/preview-clear',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  document.getElementById('memberTestNotice').textContent=previewWords('模拟卡片已清除。','Test cards cleared.','テスト表示を消去しました。');}
 catch(e){document.getElementById('memberTestNotice').textContent=e.message;}
 document.getElementById('styleSampleStatus').textContent=document.getElementById('memberTestNotice').textContent;
}
function refreshHeldMemberPreview(){
 clearTimeout(memberPreviewRefreshTimer);
 if(!memberPreviewActive||!document.getElementById('memberTestHold')?.checked)return;
 memberPreviewRefreshTimer=setTimeout(()=>sendMemberPreview(memberPreviewForce),220);
}
function memberFormChanged(event){
 const el=event.target;
 if(Object.values(MEMBER_FIELDS).includes(el.id)||el.hasAttribute('data-member-trigger')||el.closest('#memberDurationRules'))scheduleMemberSave();
 else if(el.id.startsWith('memberTest'))refreshHeldMemberPreview();
}
document.getElementById('memberPage')?.addEventListener('input',memberFormChanged);
document.getElementById('memberPage')?.addEventListener('change',memberFormChanged);
let memberHistoryRows=[],memberHistoryLimit=100,memberHistoryBusy=false,memberHistorySignature='';
function renderMemberHistory(){
 const host=document.getElementById('memberHistoryList'),query=document.getElementById('memberHistorySearch').value.toLocaleLowerCase();
 const filtered=memberHistoryRows.filter(row=>[row.name,row.uid,row.target,...(row.tags||[]),...(row.lines||[])].join(' ').toLocaleLowerCase().includes(query));
 const fragment=document.createDocumentFragment();
 for(const row of filtered.slice(0,memberHistoryLimit)){
  const item=document.createElement('article');item.style.cssText='padding:10px 4px;border-bottom:1px solid #344052';
  const heading=document.createElement('strong');heading.textContent=row.name+' · '+(row.target||'')+' · ID '+row.uid;
  const time=document.createElement('div');time.className='muted';time.textContent='首次弹出 '+new Date(row.first_at*1000).toLocaleString()+' ｜ 最后更新 '+new Date(row.updated_at*1000).toLocaleString();
  const content=document.createElement('div');content.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere';content.textContent=[...(row.tags||[]),...(row.lines||[])].join('\n');
  item.append(heading,time,content);fragment.append(item);
 }
 if(!filtered.length){const empty=document.createElement('p');empty.textContent=query?'没有匹配记录。':'还没有真实投屏提醒。';fragment.append(empty)}
 host.replaceChildren(fragment);document.getElementById('memberHistoryMore').hidden=filtered.length<=memberHistoryLimit;
 document.getElementById('memberHistoryCount').textContent='（'+filtered.length+' / '+memberHistoryRows.length+'）';
}
async function pollMemberHistory(){
 if(memberHistoryBusy||document.getElementById('memberPage').classList.contains('hidden')||!document.getElementById('memberAlertHistory').open)return;
 memberHistoryBusy=true;
 try{const data=await api('/api/member/alert-history');const signature=JSON.stringify(data.items);
  if(signature!==memberHistorySignature){memberHistoryRows=data.items;memberHistorySignature=signature;renderMemberHistory()}
 }catch(e){document.getElementById('memberHistoryCount').textContent='读取失败：'+e.message}finally{memberHistoryBusy=false}
}
document.getElementById('memberAlertHistory')?.addEventListener('toggle',pollMemberHistory);
setInterval(pollMemberHistory,2500);


async function pollMemberFeedStatus(){
 const n=document.getElementById('memberFeedStatus');
 if(!n||document.getElementById('memberPage')?.classList.contains('hidden'))return;
 try{
   const baseline={...memberSavedSnapshot};
   const s=await api('/api/member/native/status'),f=s.feed||{};
   if(memberSettingsLoaded && !memberSettingsLoading && s.geometry){
     for(const [key,value] of Object.entries(s.geometry)){
       const field=document.getElementById(MEMBER_FIELDS[key]);
       if(field && field!==document.activeElement && field.value!=='' &&
          Number(field.value)===baseline[key] && memberSavedSnapshot[key]===baseline[key]){
         field.value=value;memberSavedSnapshot[key]=value;
       }
     }
   }
   n.textContent=s.ready?
     `透明窗口已连接 · 本次处理 ${f.events||0} 条活动 · 符合条件 ${f.eligible||0} · 已显示 ${f.shown||0} · 排队 ${f.queued||0}`:
     (s.running?'透明窗口正在启动…':'透明窗口未运行');
   if(s.ready)n.textContent+=' · '+(f.positioning?'定位框已显示':'定位框已隐藏');
   if(f.last_error)n.textContent+=' · 处理异常：'+f.last_error;
   if(f.layout_warning)n.textContent+=' · '+f.layout_warning;
   if(s.error&&!s.running)n.textContent+=' · '+s.error;
 }catch(e){n.textContent='投屏连接异常：'+e.message}
}
setInterval(pollMemberFeedStatus,2500);
// One-program history DB module. No extra listener, service, or browser page.
let dbStatusPoll=null;
function dbBlockCss(){return 'width:100%;min-width:0;box-sizing:border-box;background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:9px'}
async function openHistoryDatabase(){
  let s;try{s=await api('/api/history_db/status')}catch(e){alert(e.message);return}
  const input=dbBlockCss();
  openModal('跨场次历史数据库',`<div style="font-size:12px;line-height:1.7;color:#9aabc2">本模块已整合进 Collector；不需要单独安装。直播期间也可扫描历史。本场数据从已提交的采集记录同步。</div>
  <div id="dbStatus" class="integrity-list" style="margin:10px 0">—</div>
  <div class="muted">数据库文件路径（可直接粘贴完整路径，例如 D:\\LiveDB\\collector_history.sqlite3）</div><div style="display:flex;gap:6px;margin:5px 0 12px"><input id="dbPath" style="${input};flex:1" value="${esc(s.db_path)}"><button id="dbPick" title="打开 Windows 文件夹选择器">浏览…</button></div>
  <div class="muted">历史数据扫描目录（直接粘贴完整 Windows 路径，每行一个，也可浏览添加）</div><textarea id="dbRoots" rows="3" style="${input};resize:vertical;margin:5px 0 8px">${esc((s.archive_roots||[]).join('\n'))}</textarea>
  <div style="display:flex;gap:7px;flex-wrap:wrap"><button id="dbAddRoot">浏览添加目录…</button><button id="dbSave">保存设置</button><button id="dbScan">扫描/检查更新</button></div>
  <div style="margin-top:14px" class="muted">用户历史（稳定 TikTok user_id，不使用昵称代替 ID）</div><div style="display:flex;gap:6px;margin:5px 0"><input id="dbUser" style="${input};flex:1" placeholder="TikTok user_id"><button id="dbLookup">查询</button><button id="dbOpen360" type="button">用户全景报告</button></div>
  <pre id="dbResult" style="white-space:pre-wrap;max-height:190px;overflow:auto;font-size:11px;word-break:break-word;background:#0f131a;padding:8px;border:1px solid #303844;border-radius:7px">输入用户 ID 后查询</pre>
  <div style="margin-top:13px"><label><input id="dbAlerts" type="checkbox" ${s.alerts_enabled?'checked':''}> 启用实时等级进房提醒</label><span class="muted">　用户等级 ≥ </span><input id="dbMinLevel" type="number" min="0" max="100" style="width:66px;background:#11161c;color:#eef2f7" value="${s.min_user_level??25}"></div>
  <div class="muted" style="font-size:11px;margin-top:8px">金额未知的宝箱仍保存原始事件；跨源去重、历史钻石累计与用户停留时长不作未经验证的推断。旧归档修改后将按文件版本重新导入。</div>`);
  const q=id=>document.getElementById(id);
  q('dbPick').onclick=async()=>{try{let x=await api('/api/history_db/pickfolder',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({initial:q('dbPath').value.replace(/[\\/][^\\/]*$/,'')})});if(!x.cancelled){let path=x.path.replace(/[\\/]+$/,'');q('dbPath').value=path+(path.includes('\\')?'\\':'/')+'collector_history.sqlite3'}}catch(e){alert(e.message)}};
  q('dbAddRoot').onclick=async()=>{try{let x=await api('/api/history_db/pickfolder',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({initial:q('dbRoots').value.split(/\r?\n/).filter(Boolean).slice(-1)[0]||''})});if(!x.cancelled){let rows=q('dbRoots').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);if(!rows.includes(x.path))rows.push(x.path);q('dbRoots').value=rows.join('\n')}}catch(e){alert(e.message)}};
  q('dbSave').onclick=async()=>{try{const r=await api('/api/history_db/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({db_path:q('dbPath').value,archive_roots:q('dbRoots').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),alerts_enabled:q('dbAlerts').checked,min_user_level:q('dbMinLevel').value})});await dbRefreshStatus();alert('设置已保存')}catch(e){alert(e.message)}};
  q('dbScan').onclick=async()=>{try{await api('/api/history_db/scan',{method:'POST'});dbRefreshStatus()}catch(e){alert(e.message)}};
  q('dbOpen360').onclick=()=>{const id=q('dbUser').value.trim();if(!/^\d{6,}$/.test(id)){alert('请输入稳定数字 TikTok UID');return}const t=(document.getElementById('target').value||'').trim();window.open('/audience/user?uid='+encodeURIComponent(id)+'&target='+encodeURIComponent(t),'_blank')};
  q('dbLookup').onclick=async()=>{try{const target=document.getElementById('target').value.replace(/^@/,'').trim();let x=await api('/api/history_db/user?uid='+encodeURIComponent(q('dbUser').value)+(target?'&target='+encodeURIComponent('@'+target):''));q('dbResult').textContent=JSON.stringify(humanizeDisplayedTimes(x),null,2)}catch(e){q('dbResult').textContent=e.message}};
  dbRefreshStatus();
  if(dbStatusPoll)clearInterval(dbStatusPoll);
  dbStatusPoll=setInterval(()=>{if(!document.getElementById('dbStatus')){clearInterval(dbStatusPoll);dbStatusPoll=null;return}dbRefreshStatus()},2200);
}
async function dbRefreshStatus(){const el=document.getElementById('dbStatus');if(!el)return;try{let s=await api('/api/history_db/status');const w=s.worker||{};el.textContent=`DB：${s.exists?'已创建':'尚未建库'} · 源文件 ${s.files} · 原始观察 ${s.events}\n扫描：${w.running?(w.paused_for_live?'直播期间暂停':'正在进行'):'空闲'} · 本轮文件 ${w.files_imported||0} / ${w.files_checked||0} · 本轮事件 ${w.events_imported||0}\n${w.current?'当前：'+w.current+'\n':''}${w.error?'异常：'+w.error:'上次检查：'+(w.last_scan?formatJST(w.last_scan):'尚未扫描')}`;el.style.whiteSpace='pre-wrap';}catch(e){el.textContent=e.message}}
// Cross-session history is a background enrichment layer, not the capture path.
// First *observed* user event (comment, gift, join, like, treasure...) prefetches
// a small summary. Detailed history is fetched only when the user opens it.
const dbUserCache=new Map();let dbObserveSession='',dbTasks=[],dbActive=0,dbGeneration=0,dbAutoEnabled=false;
let dbLastImport='';
async function dbCheckReady(){try{const s=await api('/api/history_db/status');const stamp=s.worker?.last_scan;if(stamp&&stamp!==dbLastImport&&s.worker?.files_imported>0){dbGeneration++;dbUserCache.clear();dbTasks=[]}if(stamp)dbLastImport=stamp;dbAutoEnabled=!!(s.enabled&&(s.events>0||s.alerts_enabled))}catch(_){dbAutoEnabled=false}}
const AUDIENCE_TITLES={zh:'用户总览',ja:'視聴者一覧',en:'Audience'};
const DB_MAX_INFLIGHT=6,DB_MAX_QUEUE=500,DB_MAX_USERS=3500;
function dbIdentity(r){const s=stOf(r),u=userObj(r)||{},b=treasureOf(r)||{};const x=pick(u,'user_id','id')||pick(b,'sender_user_id')||pick(s,'sender_user_id','user_id');return x===null||x===undefined?'':String(x)}
function dbTarget(r,st){return String(r.target||st.target||document.getElementById('target').value||'').trim()}
function dbUserKey(uid,target){return target+'|'+uid}
function dbStableUserId(key){
  const k=String(key||'');
  if(!k)return '';
  for(const r of ((latestData&&latestData.records)||[])){
    if(String(userKey(r))===k){const uid=dbIdentity(r);if(uid)return uid}
  }
  // TikTok platform ID is numeric. A nickname / display ID must never act as
  // a stable cross-session identity merely because it happens to match a label.
  return /^\d{6,}$/.test(k)?k:'';
}
function dbGetSummary(uid,target){const x=dbUserCache.get(dbUserKey(uid,target));return x&&x.status==='ready'?x.result:null}
function dbObservedLevel(r){const v=userLevel(r);return v===null||v===undefined||v===''?-1:Number(v)}
function dbObservedFan(r){const u=userObj(r)||{},v=u.fan_club_level;return v===null||v===undefined||v===''?-1:Number(v)}
function dbQueueUser(uid,target,room,record,state){
  if(!uid||uid.length>150)return;
  const key=dbUserKey(uid,target),lev=dbObservedLevel(record),fan=dbObservedFan(record);
  let existing=dbUserCache.get(key);
  if(existing){
    if(existing.status==='error'&&Date.now()-(existing.at||0)>30000){dbUserCache.delete(key)}
    else{
      if(lev>existing.bestLevel||fan>existing.bestFan){
        existing.bestLevel=Math.max(lev,existing.bestLevel);existing.bestFan=Math.max(fan,existing.bestFan);
        existing.bestRecord=record;
        if(existing.status==='ready')dbRunAlert({key,uid,target,room,state,gen:dbGeneration},record,existing.result);
      }
      return;
    }
  }
  if(dbTasks.length>=DB_MAX_QUEUE)return;
  if(dbUserCache.size>=DB_MAX_USERS){for(const k of dbUserCache.keys()){if(dbUserCache.size<DB_MAX_USERS/2)break;dbUserCache.delete(k)}}
  const item={key,uid,target,room,record,state,gen:dbGeneration};
  dbUserCache.set(key,{status:'loading',at:Date.now(),bestLevel:lev,bestFan:fan,bestRecord:record});
  dbTasks.push(item);dbDrain();
}
async function dbRunAlert(t,r,hist){
  try{
    const level=userLevel(r),u=userObj(r)||{},fl=u.fan_club_level;
    const v=await api('/api/history_db/visit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:t.uid,user_level:level,fan_level:fl,room_id:t.room,target:t.target,collector_session_id:r.collector_session_id||t.state.session_dir||''})});
    if(t.gen!==dbGeneration||!v.notify)return;
    const previous=(hist.history||[])[0],who=userOf(r);
    let box=document.getElementById('dbReturnAlert');if(!box){box=document.createElement('div');box.id='dbReturnAlert';box.style.cssText='position:fixed;right:18px;top:65px;max-width:360px;z-index:65;background:#202b3e;border:1px solid #6280ad;color:#eef2f7;padding:14px;border-radius:10px;box-shadow:0 6px 30px #0009;font-size:13px';document.body.appendChild(box)}
    box.innerHTML=`<b>重点用户出现：${esc(who)} · Lv${esc(level??'?')}</b><div style="margin-top:7px">${previous?'上次观察：'+esc(formatJST(previous.last_seen))+' · 评论 '+esc(previous.comments)+' · 礼物事件 '+esc(previous.gifts):'历史库未记录该用户（不代表首次到访）'}</div><button style="margin-top:9px" id="dbAlertClose">关闭</button>`;
    document.getElementById('dbAlertClose').onclick=()=>box.remove();
  }catch(_){/* Never block capture or current-event display for an alert. */}
}
function dbDrain(){while(dbActive<DB_MAX_INFLIGHT&&dbTasks.length){const t=dbTasks.shift();if(t.gen!==dbGeneration)continue;dbActive++;(async()=>{
  try{
    const query='/api/history_db/user?uid='+encodeURIComponent(t.uid)+(t.target?'&target='+encodeURIComponent(t.target):'')+(t.room?'&exclude_room='+encodeURIComponent(t.room):'')+'&limit=8';
    const hist=await api(query);
    if(t.gen!==dbGeneration)return;
    const pending=dbUserCache.get(t.key);
    const best=pending&&pending.bestRecord||t.record;
    dbUserCache.set(t.key,{status:'ready',result:hist,at:Date.now(),bestRecord:best,bestLevel:pending?.bestLevel??dbObservedLevel(best),bestFan:pending?.bestFan??dbObservedFan(best)});
    dbMaybeUpdateCard(t.uid,t.target,hist);
    dbRunAlert(t,best,hist);
  }catch(e){if(t.gen===dbGeneration)dbUserCache.set(t.key,{status:'error',error:String(e.message||e),at:Date.now()})}
  finally{dbActive--;dbDrain()}
})();}}
function dbObserveLive(d){
  if(historyMode||!dbAutoEnabled)return;
  const st=d.state||{},sid=String(st.session_dir||'');
  if(sid!==dbObserveSession){dbObserveSession=sid;dbGeneration++;dbUserCache.clear();dbTasks=[]}
  if(st.status!=='running'&&st.status!=='reconnecting')return;
  // API recent buffer can contain earlier records after browser reload; first
  // observation still deserves a lookup. Per-session user key prevents repeats.
  for(const r of d.records||[]){
    const uid=dbIdentity(r);if(!uid)continue;
    dbQueueUser(uid,dbTarget(r,st),String(r.room_id||st.room_id||''),r,st);
  }
}
function dbSummaryHtml(h){
  if(!h)return '<span class="muted">历史数据尚未读取</span>';
  if(h.not_initialized)return '历史数据库尚未建立：可从「历史数据库」选择归档扫描目录';
  const rows=h.history||[],last=rows[0];
  if(!last)return '在已导入的历史中未找到该用户；不代表他以前没有来过';
  const nums=rows.reduce((n,r)=>n+Number(r.comments||0),0);
  return `<b>跨历史：最近 ${rows.length} 场（仅已导入记录）</b><br>上次观察：${esc(last.last_seen?formatJST(last.last_seen):'未知')} · 评论 ${esc(last.comments??'未知')} · 礼物事件 ${esc(last.gifts??'未知')} · 宝箱相关 ${esc(last.treasure_observations??'未知')}<br><span class="muted">最近 ${rows.length} 场观察到的评论 ${nums} 条；数据覆盖不完整时不能认定未出现。</span>`;
}
function dbMaybeUpdateCard(uid,target,h){
  const box=document.getElementById('dbUserSummary');if(!box)return;
  if(box.dataset.dbuid===uid&&box.dataset.dbtarget===target)box.innerHTML=dbSummaryHtml(h);
}
function showCachedUserSummary(u,key){
  const box=document.getElementById('dbUserSummary');if(!box)return;
  const uid=dbStableUserId(key),target=dbTarget({},(latestData&&latestData.state)||{});
  box.dataset.dbuid=uid;box.dataset.dbtarget=target;
  // Nickname is not a stable identity: never falsely correlate people by name.
  if(!uid){box.textContent='此用户没有可确认的 TikTok 平台 ID，暂不能跨历史关联；本场活动仍可查看。';return}
  const c=dbUserCache.get(dbUserKey(uid,target));
  if(c&&c.status==='ready')box.innerHTML=dbSummaryHtml(c.result);
  else if(c&&c.status==='error')box.textContent='历史查询失败：'+c.error;
  else{box.textContent='历史摘要查询中……';dbQueueUser(uid,target,String(((latestData||{}).state||{}).room_id||''),{structured:{user:{user_id:uid}},target},(latestData&&latestData.state)||{})}
}
const HIST_KINDS=[['all','全部'],['comment','评论／表情'],['gift','礼物'],['treasure_box','宝箱'],['join','入场'],['like','点赞'],['share','分享'],['follow','关注'],['unknown','未识别'],['other','其他']];
let histBrowser=null;
function renderHistoricalEvents(rows){
  return (rows||[]).map(e=>{const r=e.record||{},s=stOf(r),g=giftOf(r)||{},b=treasureOf(r)||{};
    const k=kindOf(r)==='unknown'?e.event_kind:kindOf(r),name=pick(s,'message','original_message','comment','content')||e.content||'',gift=pick(g,'name_ja','name_en','name','gift_id')||e.gift_id||'',value=pick(g,'diamond_count')??e.gift_diamonds,boxId=pick(b,'envelope_id')||e.envelope_id;
    const desc=k==='gift'?`${esc(gift)} · ×${esc(e.gift_quantity??pick(g,'quantity','repeat_count')??'未知')} · 单价 ${esc(value??'未知')}`:((k==='envelope'||k==='treasure_box'||k==='portal_result')?`宝箱 ${esc(boxId||'ID 未知')} · 金额 ${esc(pick(b,'diamond_count','total_spend_coins','treasure_pool_coins')??'未知')}`:esc(name||'—'));
    return `<div class="nestedline" style="padding:9px 0"><b>${esc(formatJST(e.event_time||e.captured_at||'时间未知'))}</b> · ${esc(k||'unknown')} · ${esc(e.nickname||'—')}<div style="margin:4px 0;overflow-wrap:anywhere">${desc}</div><details><summary class="muted" style="cursor:pointer">完整事件字段与来源</summary><pre style="max-height:280px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere">${esc(JSON.stringify(e.record??{raw_preview:e.raw_preview},null,2))}</pre><small class="muted">RoomID ${esc(e.room_id||'未知')} · MsgID ${esc(e.msg_id||'未知')} · ${esc(e.parse_state)}</small></details></div>`;
  }).join('')||'<div class="muted" style="padding:18px">当前筛选条件下没有已导入的事件。</div>';
}
async function openHistoricalActivities(u,key){
  const uid=dbStableUserId(key);if(!uid){alert('缺少稳定 TikTok 平台用户 ID，不能仅凭昵称关联历史；请使用「仅查看本场」。');return}
  const target=dbTarget({},(latestData&&latestData.state)||{});
  histBrowser={uid,target,kind:'all',session:'',cursor:null,rows:[],loading:false,request:0};
  openModal('跨历史全部活动 · '+String(u.user||uid),`<div class="muted" style="margin-bottom:10px">平台用户 ID: ${esc(uid)} · 只查询已导入的历史。当前直播未归档的事件继续在原 UI 显示。</div><div id="histSummary" class="integrity-list">查询中……</div><div class="modalactions" style="flex-wrap:wrap"><select id="histKind" style="background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:8px">${HIST_KINDS.map(([k,n])=>`<option value="${k}">${n}</option>`).join('')}</select><select id="histSession" style="background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:8px;max-width:350px"><option value="">全部历史场次</option></select><button id="histRefresh">刷新</button><button id="histCurrent">查看本场</button></div><div id="histRows" style="margin-top:12px">历史活动查询中……</div><div class="modalactions"><button id="histMore" class="hidden">加载更多历史事件</button><span id="histProgress" class="muted"></span></div>`);
  document.getElementById('histKind').onchange=e=>{histBrowser.kind=e.target.value;historyReload()};
  document.getElementById('histSession').onchange=e=>{histBrowser.session=e.target.value;historyReload()};
  document.getElementById('histRefresh').onclick=()=>historyReload();
  document.getElementById('histMore').onclick=()=>historyMore();
  document.getElementById('histCurrent').onclick=()=>{closeModal();setPage('all');const q=u.unique_id||u.user;document.getElementById('searchBox').value=q;searchTerm=String(q).toLowerCase();render(latestData,true)};
  try{
    const h=await api('/api/history_db/user?uid='+encodeURIComponent(uid)+(target?'&target='+encodeURIComponent(target):'')+'&limit=200');
    if(!histBrowser||histBrowser.uid!==uid||!document.getElementById('histSummary'))return;
    document.getElementById('histSummary').innerHTML=dbSummaryHtml(h);
    const sl=document.getElementById('histSession');for(const r of h.history||[]){const name=r.observed_session;if(!name)continue;const opt=document.createElement('option');opt.value=name;opt.textContent=(r.first_seen||'?')+' · '+(r.room_id||'场次ID未知')+' · 事件 '+r.observations;sl.appendChild(opt)}
  }catch(e){const el=document.getElementById('histSummary');if(el)el.textContent='历史摘要查询失败：'+e.message}
  await historyReload();
}
async function historyReload(){if(!histBrowser)return;histBrowser.cursor=null;histBrowser.rows=[];histBrowser.request++;histBrowser.loading=false;await historyMore()}
async function historyMore(){
  const h=histBrowser,box=document.getElementById('histRows');if(!h||!box||h.loading)return;
  const ticket=h.request;h.loading=true;document.getElementById('histProgress').textContent='查询中……';
  try{const url='/api/history_db/events?uid='+encodeURIComponent(h.uid)+(h.target?'&target='+encodeURIComponent(h.target):'')+'&kind='+encodeURIComponent(h.kind)+(h.session?'&session='+encodeURIComponent(h.session):'')+(h.cursor?'&cursor='+encodeURIComponent(h.cursor):'')+'&limit=40';const result=await api(url);
    if(histBrowser!==h||h.request!==ticket||!document.getElementById('histRows'))return;
    h.rows.push(...(result.events||[]));h.cursor=result.next_cursor;
    box.innerHTML=renderHistoricalEvents(h.rows);document.getElementById('histProgress').textContent=`已显示 ${h.rows.length} 条${h.cursor?' · 还有更多':' · 本筛选已加载完'}`;
    document.getElementById('histMore').classList.toggle('hidden',!h.cursor);
  }catch(e){if(histBrowser===h&&document.getElementById('histProgress'))document.getElementById('histProgress').textContent='查询失败：'+e.message}
  finally{if(h.request===ticket)h.loading=false}
}

const TLC_CONTROL_TOKEN='__TLC_CONTROL_TOKEN__';async function api(path,opts){opts=opts||{};const method=String(opts.method||'GET').toUpperCase();if(method!=='GET'&&method!=='HEAD'){opts.headers=Object.assign({},opts.headers||{}, {'X-TLC-Control-Token':TLC_CONTROL_TOKEN})}const r=await fetch(path,opts),j=await r.json();if(!r.ok)throw new Error(j.error||r.statusText);return j}
function openHistory(){window.open('/history','_blank')}
async function optionalSettings(){try{const cfg=await api('/api/optional_sources');const labels={node_connector:'Node Connector',node_connector_auth:'Node Connector · Auth',piratetok_js:'PirateTok JS',tikfinity:'TikFinity · Local',browser_dom:'Browser DOM'};const rows=Object.keys(labels).map(k=>'<label style="display:flex;align-items:center;gap:10px;padding:9px"><input type="checkbox" data-route="'+k+'" '+(cfg[k]?'checked':'')+'>'+labels[k]+'</label>').join('');openModal(tr('optTitle'),rows+'<div class="modalactions"><button id="saveRoutes">'+esc(tr('optSave'))+'</button></div>');document.getElementById('saveRoutes').onclick=async()=>{try{const values=Object.fromEntries([...document.querySelectorAll('[data-route]')].map(el=>[el.dataset.route,el.checked]));await api('/api/optional_sources',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(values)});closeModal()}catch(e){alert(e.message)}}}catch(e){alert(e.message)}}
function openReports(){const t=(document.getElementById('target')?.value||'').trim();window.open('/reports?target='+encodeURIComponent(t)+'&lang='+encodeURIComponent(lang),'_blank')}
function openAudience(){const t=(document.getElementById('target')?.value||'').trim();window.open('/audience?target='+encodeURIComponent(t),'_blank')}
function openAudienceUserFromKey(key){const id=dbStableUserId(key);if(!id){openUserCard(key);return}const t=dbTarget({},latestData?.state||{});const path='/audience/user?uid='+encodeURIComponent(id)+'&target='+encodeURIComponent(t);openModal(tr('userCard'),'<iframe title="User 360" style="width:100%;height:65vh;border:0" src="'+esc(path)+'"></iframe>')}
function openTreasureWindow(){window.open('/treasure_window?lang='+encodeURIComponent(lang),'treasure_projection_'+location.port,'width=920,height=640,resizable=yes,scrollbars=yes')}
let authQrPoll=null;
function authQrPhaseText(q){const p=(q&&q.phase)||'idle';if(p==='launching')return tr('authQrLaunching');if(p==='waiting')return tr('authQrWaiting');if(p==='success')return tr('authQrSuccess');if(p==='error')return `${tr('authQrError')}: ${(q&&q.detail)||''}`;if(p==='cancelled')return (q&&q.detail)||tr('authQrCancel');return ''}
function stopAuthQrPoll(){if(authQrPoll){clearInterval(authQrPoll);authQrPoll=null}}
async function refreshAuthModalState(){try{const s=await api('/api/auth');const stateEl=document.getElementById('authStateText'),qrEl=document.getElementById('authQrState'),acctEl=document.getElementById('authAccountText');if(stateEl)stateEl.textContent=s.enabled?tr('authEnabled'):tr('authAnonymous');if(acctEl){const a=s.monitor_account||{};const tag=a.unique_id?'@'+a.unique_id:(a.nickname||'');acctEl.textContent=s.enabled?(tag||tr('authIdentityUnknown')):''}if(qrEl)qrEl.textContent=authQrPhaseText(s.qr||{});if(s.qr&&['success','error','cancelled'].includes(s.qr.phase))stopAuthQrPoll();return s}catch(e){stopAuthQrPoll();const qrEl=document.getElementById('authQrState');if(qrEl)qrEl.textContent=e.message;return null}}
async function openAuthSettings(){try{stopAuthQrPoll();const s=await api('/api/auth');const disabled=s.active_session?'disabled':'';const state=s.enabled?tr('authEnabled'):tr('authAnonymous');const acct=s.monitor_account||{},acctTag=acct.unique_id?'@'+acct.unique_id:(acct.nickname||'');openModal(tr('authTitle'),`<div class="integrity-list"><b id="authStateText">${esc(state)}</b>${s.enabled?`<br><b>${esc(tr('authAccount'))}：</b> <span id="authAccountText">${esc(acctTag||tr('authIdentityUnknown'))}</span>`:`<span id="authAccountText"></span>`}<br>${esc(tr('authWhy'))}</div><div style="margin-top:14px;padding:14px;border:1px solid #303844;border-radius:9px;background:#11161c"><div>${esc(tr('authQrHint'))}</div><div id="authQrState" class="muted" style="margin-top:8px">${esc(authQrPhaseText(s.qr||{}))}</div><div class="modalactions" style="justify-content:flex-start"><button id="authQrStartBtn" ${disabled}>${esc(tr('authQrStart'))}</button><button id="authQrCancelBtn" ${disabled}>${esc(tr('authQrCancel'))}</button></div></div><div class="warn" style="margin-top:12px">${esc(tr('authWarning'))}</div><div class="muted" style="margin-top:7px">${esc(tr('authNeverShare'))}</div>${s.active_session?`<div class="warn" style="margin-top:10px">${esc(tr('authBusy'))}</div>`:''}<details style="margin-top:14px"><summary style="cursor:pointer">${esc(tr('authAdvanced'))}</summary><div style="margin-top:12px"><div class="muted">sessionid</div><input id="authSessionId" type="password" autocomplete="off" style="width:100%;margin-top:6px;background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:10px" placeholder="${esc(s.configured?tr('authStoredPlaceholder'):tr('authSessionPlaceholder'))}" ${disabled}></div><div style="margin-top:12px"><div class="muted">tt-target-idc</div><input id="authTargetIdc" style="width:100%;margin-top:6px;background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:10px" value="${esc(s.target_idc||'')}" placeholder="useast1a / sg1 / ..." ${disabled}></div><label style="display:flex;gap:8px;align-items:flex-start;margin-top:13px;font-size:12px"><input id="authAck" type="checkbox" ${disabled}><span>${esc(tr('authAck'))}</span></label><div class="modalactions"><button id="authSaveBtn" ${disabled}>${esc(tr('authSave'))}</button></div></details><div class="modalactions"><button id="authDisableBtn" ${disabled}>${esc(tr('authDisable'))}</button></div>`);if(!s.active_session){document.getElementById('authQrStartBtn').onclick=async()=>{if(!confirm(tr('authAck')))return;await api('/api/auth/qr/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({acknowledged:true})});await refreshAuthModalState();stopAuthQrPoll();authQrPoll=setInterval(refreshAuthModalState,1000)};document.getElementById('authQrCancelBtn').onclick=async()=>{await api('/api/auth/qr/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refreshAuthModalState()};document.getElementById('authSaveBtn').onclick=async()=>{const sid=document.getElementById('authSessionId').value.trim(),idc=document.getElementById('authTargetIdc').value.trim(),ack=document.getElementById('authAck').checked;if(!sid&&s.configured){alert(tr('authReenter'));return}await api('/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:true,sessionid:sid,tt_target_idc:idc,acknowledged:ack})});await refreshAuthModalState()};document.getElementById('authDisableBtn').onclick=async()=>{await api('/api/auth/qr/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await api('/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:false})});await refreshAuthModalState()}}if(s.qr&&['launching','waiting'].includes(s.qr.phase)){authQrPoll=setInterval(refreshAuthModalState,1000)}}catch(e){alert(e.message)}}
async function openStorageSettings(){try{const s=await api('/api/storage');const disabled=s.active_session?'disabled':'';openModal(tr('storageTitle'),`<div class="integrity-list">${esc(tr('storageHint'))}</div><div style="margin-top:14px"><div class="muted">${esc(tr('storageCurrent'))}</div><input id="storagePathInput" style="width:100%;margin-top:6px;background:#11161c;color:#eef2f7;border:1px solid #303844;border-radius:7px;padding:10px" value="${esc(s.data_root||'')}" ${disabled}></div>${s.active_session?`<div class="warn" style="margin-top:10px">${esc(tr('storageBusy'))}</div>`:''}<div class="modalactions"><button id="storageDefaultBtn" ${disabled}>${esc(tr('storageDefault'))}</button><button id="storageApplyBtn" ${disabled}>${esc(tr('storageApply'))}</button></div>`);if(!s.active_session){document.getElementById('storageApplyBtn').onclick=async()=>{const p=document.getElementById('storagePathInput').value;const r=await api('/api/storage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})});document.getElementById('storagePathInput').value=r.data_root||p;closeModal();await refreshNow(true)};document.getElementById('storageDefaultBtn').onclick=async()=>{await api('/api/storage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({use_default:true})});closeModal();await refreshNow(true)}}}catch(e){alert(e.message)}}async function startCollector(){try{await api('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:document.getElementById('target').value})});analyticsData=null;await refreshNow(true)}catch(e){alert(e.message)}}function stopCollector(){const zh=lang==='zh',ja=lang==='ja';const title=zh?'如何结束采集？':ja?'収集をどう終了しますか？':'How should collection stop?';const full=zh?'■ 彻底停止':ja?'■ 完全停止':'■ Stop completely';const wait=zh?'● 结束本场并等待下一场':ja?'● 今回を終了して次のLIVEを待機':'● End this LIVE and wait for the next';const hint=zh?'“等待下一场”会关闭当前所有连接，只保留低频直播状态检查；检测到新的 RoomID 后自动创建新场次。':ja?'待機中は現在の接続を全て閉じ、低頻度のLIVE確認だけを行います。新しいRoomIDを検出すると新規セッションを開始します。':'Waiting closes all current connections and keeps only a low-frequency LIVE probe; a new RoomID starts a fresh session.';openModal(title,`<div class="integrity-list">${esc(hint)}</div><div class="modalactions" style="margin-top:16px;display:flex;gap:10px;flex-wrap:wrap"><button id="stopFullBtn" class="stop">${esc(full)}</button><button id="stopWaitBtn" class="start">${esc(wait)}</button></div>`);document.getElementById('stopFullBtn').onclick=()=>submitStop('full');document.getElementById('stopWaitBtn').onclick=()=>submitStop('wait_next')}async function submitStop(mode){try{await api('/api/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})});closeModal();await refreshNow(true)}catch(e){alert(e.message)}}async function exitInstance(){if(!confirm(tr('exitConfirm')))return;try{await api('/api/shutdown',{method:'POST'});document.body.innerHTML=`<div style="padding:40px;color:#eef2f7;background:#0d1014;min-height:100vh"><h2>${esc(tr('exited'))}</h2></div>`}catch(e){alert(e.message)}}
async function refreshNow(force=false){try{const d=historyMode?await api('/api/history_bundle?id='+encodeURIComponent(historyId)+'&range='+encodeURIComponent(rankRange)):await api('/api/state');dbObserveLive(d);if(!historyMode&&currentPage==='treasure_box'){const x=await api('/api/treasures');d.records=x.records||[]}else if(!historyMode&&currentPage==='tt_system'){const x=await api('/api/tt_system');d.records=x.records||[]}if(historyMode)analyticsData=d.analytics||null;render(d,force);if(isRankView()&&!historyMode)refreshAnalytics(false)}catch(e){document.getElementById('statusText').textContent=tr('guiError');document.getElementById('dot').className='bad';document.getElementById('targetLabel').textContent=e.message}}async function pollLoop(){await refreshNow(false);if(isTimedGiftView())await refreshTimedGifts(false);if(currentPage==='gift_catalog'&&giftCatalogData&&giftCatalogData.status&&giftCatalogData.status.updating)await refreshGiftCatalog();setTimeout(pollLoop,document.hidden?2000:700)}
// Treasure projection keeps the shared page-specific column resolver above.
function treasureGroupRows(records){const m=new Map();for(let i=0;i<records.length;i++){const r=records[i];if(kindOf(r)!=='treasure_box')continue;const b=treasureOf(r),id=String(pick(b,'envelope_id')||''),key=id||('__noid__'+recordKey(r,i));let g=m.get(key);if(!g)g={key,id,first_time:timeOf(r),user:userOf(r),people:null,biz:null,business_kind:'',amounts:new Set(),legacyAmounts:new Set(),sources:new Set(),legacySources:new Set(),events:[]};g.events.push(r);const bt=pick(b,'business_type');if((g.biz===null||g.biz===undefined||g.biz==='')&&bt!==null&&bt!==undefined&&bt!=='')g.biz=bt;if(!g.business_kind)g.business_kind=String(pick(b,'business_kind')||'');const fd=pick(b,'_forensics');if(fd&&typeof fd==='object'){g.forensics=fd;const latest=fd.latest||{},mc=Number(latest.target_1000_candidate_count||0),pc=Array.isArray(fd.piratetok_temporal_1000_candidates)?fd.piratetok_temporal_1000_candidates.length:0;g.candidate1000=Math.max(Number(g.candidate1000||0),mc+pc)}const a=Number(b.diamond_count)>0?b.diamond_count:b.treasure_pool_coins;if(Number(a)>0){g.amounts.add(String(a));const src=pick(b,'amount_source')||pick(r,'source');if(src)g.sources.add(String(src));}for(const c of (b.amount_candidates||[])){if(Number(c.amount)>0){g.amounts.add(String(c.amount));if(c.amount_source||c.source)g.sources.add(String(c.amount_source||c.source));}}const legacy=pick(b,'legacy_portal_total_coins');if(Number(legacy)>0){g.legacyAmounts.add(String(legacy));for(const src of (b.legacy_portal_sources||[]))g.legacySources.add(String(src));if(!g.legacySources.size){const src=pick(r,'source');if(src)g.legacySources.add(String(src));}}if(b.lifecycle)g.lifecycle=b.lifecycle;const p=pick(b,'people_count','recipient_count');if(g.people===null&&meaningful(p))g.people=p;m.set(key,g)}for(const g of m.values()){g.conflict=g.amounts.size>1;g.amount=g.amounts.size===1?[...g.amounts][0]:null;g.legacyConflict=g.legacyAmounts.size>1;g.legacy=g.legacyAmounts.size===1?[...g.legacyAmounts][0]:null}return [...m.values()]}
function treasureBizLabel(g){const n=Number(g.biz);if(g.business_kind==='portal'||n===4)return tr('portal');if(n===1)return tr('normalTreasure');if(n===19)return 'Super Fan Box';return g.biz??'—'}
function treasureGroupRowHtml(g){const open=expandedKey===g.key,displayAmount=(!g.legacyConflict&&g.legacy)?g.legacy:g.amount,compat=Boolean(!g.legacyConflict&&g.legacy),status=g.legacyConflict?'LEGACY CONFLICT':g.conflict?'CONFLICT':compat?`${tr('legacyCompat')} · ${tr('protocolAmount')} ${g.amount||'未知'}`:g.amount?(g.sources.size>1?'verified sources':'single-source'):(g.lifecycle==='cleanup'?'已结束 · 金额未知':'金额未知'),diagSuffix=(!displayAmount&&Number(g.candidate1000||0)>0)?` · 1000候选 ${Number(g.candidate1000)}`:'',cls=(g.conflict||g.legacyConflict)?'bad':!displayAmount?'warn':'';let h=`<tr class="expandable ${cls}" data-expandkey="${esc(g.key)}"><td>${esc(g.first_time)}</td><td>${esc(g.user||'—')}</td><td>${esc(treasureBizLabel(g))}</td><td><b>${esc(displayAmount||'未知')}</b> ${compat?`<span class="pill">${esc(tr('legacyCompat'))}</span>`:(Number(displayAmount)>=1000?'<span class="pill">1000+</span>':'')} <small>${compat?`${esc(tr('protocolAmount'))} ${esc(g.amount||'—')}`:(g.amount?(g.sources.size>1?'verified sources':'single-source'):'')}</small></td><td>${esc(status+diagSuffix)}</td><td>${esc(g.id||'—')}</td><td>${esc(g.events.length)}</td></tr>`;if(open)h+=`<tr class="nested"><td colspan="7"><div class="nestedbox"><div class="muted" style="margin-bottom:7px">人数/领取数: ${esc(g.people??'未知')}</div>${g.events.map((r,i)=>`<div class="nestedline"><b>${esc(i?tr('treasureLater',{n:i+1}):tr('treasureFirst'))}</b> · ${esc(timeOf(r))}<pre>${esc(JSON.stringify(stOf(r),null,2))}</pre></div>`).join('')}</div></td></tr>`;return h}
// v3.6 health override: optional source failures stay diagnostic, not sticky faults.
function strictSystemHealth(state,p){state=state||{};p=p||{};const v3=state.v3||{},primary=String(state.status||''),auth=state.auth||{},required=new Set(Array.isArray(v3.expected_sources)?v3.expected_sources:[]),issues=[];let level='normal';if(!['starting','running','reconnecting'].includes(primary))return{level:'normal',message:''};const primaryName=auth.enabled?'authenticated':'anonymous';if(primaryName)required.add(primaryName);const check=(name,s,label)=>{if(!required.has(name))return;s=s||{};const st=String(s.connection_state||s.state||'disabled').toLowerCase();if(!['running','connected','receiving'].includes(st)){if(st==='error')level='bad';else if(level==='normal')level='warn';issues.push(label+': '+st+(s.error_class?' / '+s.error_class:''))}};check(primaryName,state.reconnect||{},'primary');if(auth.enabled)check('anonymous',state.shadow||{},'anonymous');check('direct',state.direct||{},'direct');for(const [name,s] of Object.entries(state.aux_sources||{}))check(name,s,name);if(v3.pipeline_error){level='bad';issues.push('V3 pipeline: '+String(v3.pipeline_error).slice(0,120))}if(v3.storage_error_active){level='bad';issues.push('V3 storage currently unhealthy')}const inc=Array.isArray(v3.active_incidents)?v3.active_incidents:[];for(const x of inc.slice(0,3)){issues.push('['+String(x.code||'INCIDENT')+'] '+String(x.message||''));if(String(x.severity||'').toLowerCase()==='bad')level='bad';else if(level==='normal')level='warn'}if(v3.current_full_health===false&&level==='normal'){level='warn';issues.push('V3: '+(v3.health_dimensions?.readiness||'not ready'))}if(v3.integrity&&v3.current_full_health!==true&&v3.integrity!=='full'){if(level==='normal')level='warn';issues.push('V3 integrity: '+v3.integrity)}if(v3.health_dimensions?.progress==='stalled'){if(level==='normal')level='warn';issues.push('V3 progress stalled')}if(!issues.length)return{level:'normal',message:''};return{level,message:tr('healthNotFull')+'：'+[...new Set(issues)].join('；')+'。 '+(primary==='running'?tr('healthAvailabilityOk'):tr('healthAvailabilityRisk'))+' · '+(v3.integrity==='full'?tr('healthIntegrityFull'):tr('healthIntegrityPartial'))}}
Object.assign(I18N.zh,{optTitle:'可选线路',optSave:'保存，下场生效',wsLive:'直播采集',wsHistory:'历史与用户',wsProject:'投屏',wsManage:'实例管理'});Object.assign(I18N.en,{optTitle:'Optional sources',optSave:'Save for next session',wsLive:'Live collection',wsHistory:'History and viewers',wsProject:'Projection',wsManage:'Instance settings'});Object.assign(I18N.ja,{optTitle:'オプション接続',optSave:'保存して次回から適用',wsLive:'ライブ収集',wsHistory:'履歴とユーザー',wsProject:'投影',wsManage:'インスタンス管理'});applyLanguage();setInterval(updateFollowState,500);if(historyMode){document.getElementById('target').disabled=true;document.getElementById('startBtn').disabled=true;document.getElementById('stopBtn').disabled=true;document.getElementById('exitBtn').classList.add('hidden');const gc=document.querySelector('#nav button[data-page=gift_catalog]');if(gc)gc.classList.add('hidden');refreshNow(true)}else{dbCheckReady();setInterval(dbCheckReady,30000);pollLoop();}
</script></body></html>'''.replace("__VERSION__", APP_VERSION).replace("__INSTANCE__", INSTANCE_ID)


def gift_timer_window_html():
    return r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>TikTok LIVE · Timed Gifts</title><style>
:root{color-scheme:dark;--bg:#080b0f;--panel:#151a21;--line:#303844;--text:#f5f7fa;--muted:#9aa5b4}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:Segoe UI,Arial,"Microsoft YaHei",sans-serif}.wrap{padding:18px}.head{display:flex;justify-content:space-between;align-items:end;gap:12px;margin-bottom:12px}.title{font-size:27px;font-weight:800}.muted{color:var(--muted);font-size:12px}.stats{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px}.stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px}.stat b{font-size:24px}.tools{display:flex;gap:8px;margin-bottom:10px}select{background:#11161c;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:8px}.rows{display:flex;flex-direction:column;gap:7px}.row{display:grid;grid-template-columns:90px minmax(170px,1.2fr) minmax(220px,1.5fr) 90px 110px;gap:10px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:10px 12px}.rank{font-size:17px;font-weight:800}.who,.gift{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.val{font-size:19px;font-weight:800}.empty{padding:50px;text-align:center;color:var(--muted)}@media(max-width:760px){.row{grid-template-columns:70px 1fr 100px}.gift{display:none}}
</style></head><body><div class="wrap"><div class="head"><div><div class="title">定时礼物统计</div><div class="muted">只读投屏 · 与总榜共用同一事件数据</div></div><div id="state" class="muted"></div></div><div class="stats"><div class="stat">总额<br><b id="total">0</b></div><div class="stat">礼物件数<br><b id="qty">0</b></div><div class="stat">送礼用户<br><b id="users">0</b></div></div><div class="tools"><select id="sort"><option value="time">按时间</option><option value="users">按用户金额</option><option value="gifts">按礼物总金额</option><option value="gift_qty">按礼物总数量</option></select></div><div id="rows" class="rows"></div><div id="empty" class="empty">暂无数据</div></div><script>
const esc=x=>String(x??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));const tm=t=>{const m=String(t||'').match(/T(\d\d:\d\d:\d\d)/);return m?m[1]:String(t||'').slice(-8)};const fd=s=>{s=Math.max(0,Math.floor(Number(s)||0));return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')};let data=null;function giftName(x){return esc(x.en||'Gift')+(x.ja?' / '+esc(x.ja):'')}function render(){const d=data||{},sum=d.summary||{},mode=document.getElementById('sort').value;document.getElementById('total').textContent=Number(sum.gift_value||0).toLocaleString();document.getElementById('qty').textContent=Number(sum.gift_qty||0).toLocaleString();document.getElementById('users').textContent=Number(sum.gift_users||0).toLocaleString();document.getElementById('state').textContent=!d.started?'未开始':d.active?('计时中 '+fd(d.elapsed_sec)+(d.remaining_sec!=null?' / 剩余 '+fd(d.remaining_sec):'')):('已停止 '+fd(d.elapsed_sec));let a=mode==='users'?(d.gift_users||[]):mode==='gifts'?(d.gifts||[]): (d.events||[]);document.getElementById('empty').style.display=a.length?'none':'block';document.getElementById('rows').innerHTML=a.map((x,i)=>{if(mode==='time')return `<div class="row"><div class="rank">${esc(tm(x.time))}</div><div class="who">${esc(x.user||'—')}</div><div class="gift">${giftName(x)}</div><div>×${esc(x.qty)}</div><div class="val">${esc(x.value)}</div></div>`;if(mode==='users')return `<div class="row"><div class="rank">#${i+1}</div><div class="who">${esc(x.user||'—')}</div><div class="gift">${esc((x.gifts||[]).map(g=>(g.ja||g.en)+' ×'+g.qty).join(' / '))}</div><div>×${esc(x.qty)}</div><div class="val">${esc(x.value)}</div></div>`;return `<div class="row"><div class="rank">#${i+1}</div><div class="who">${giftName(x)}</div><div class="gift">${esc((x.users||[]).map(u=>u.user+' '+u.value).join(' / '))}</div><div>×${esc(x.qty)}</div><div class="val">${esc(x.value)}</div></div>`}).join('')}async function load(){try{const r=await fetch('/api/gift_timer',{cache:'no-store'});data=await r.json();render()}catch(e){document.getElementById('state').textContent=e.message}}document.getElementById('sort').onchange=render;load();setInterval(load,700);
</script></body></html>"""

def treasure_window_html():
    return r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>TikTok LIVE · Treasure / Portal</title><style>
:root{color-scheme:dark;--bg:#080b0f;--panel:#151a21;--line:#303844;--text:#f5f7fa;--muted:#9aa5b4;--accent:#8eb4ff}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:Segoe UI,Arial,"Microsoft YaHei",sans-serif}.wrap{padding:18px}.head{display:flex;align-items:end;justify-content:space-between;gap:12px;margin-bottom:13px}.title{font-size:27px;font-weight:800}.sub{font-size:12px;color:var(--muted)}.rows{display:flex;flex-direction:column;gap:9px}.card{display:grid;grid-template-columns:105px minmax(180px,1.3fr) 115px 115px 115px;gap:11px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:13px 15px}.time{font-size:18px;font-weight:800}.who{min-width:0}.uid{font-size:19px;font-weight:800;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.nick{font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.val .k{font-size:11px;color:var(--muted)}.val .v{font-size:20px;font-weight:800;margin-top:2px}.portal{border-left:4px solid #9e86ff}.empty{padding:60px;text-align:center;color:var(--muted)}@media(max-width:720px){.card{grid-template-columns:85px 1fr 90px}.card .extra{display:none}}
</style></head><body><div class="wrap"><div class="head"><div><div class="title" id="title"></div><div class="sub" id="sub"></div></div><div class="sub" id="status"></div></div><div class="rows" id="rows"></div><div class="empty" id="empty"></div></div><script>
const I={zh:{title:'最近宝箱 / Portal',sub:'给 MC / 团员看的只读投屏窗口',empty:'暂无宝箱数据',portal:'Portal',portalIncomplete:'Portal（仅关闭事件）',box:'普通宝箱',total:'显示金额',legacy:'旧版兼容',pool:'协议金额',auxP:'领取人数',auxB:'人数',events:'事件'},en:{title:'Recent Treasure / Portal',sub:'Read-only projection view for MC / members',empty:'No treasure data',portal:'Portal',portalIncomplete:'Portal (cleanup only)',box:'Treasure Box',total:'Display Amount',legacy:'legacy compat',pool:'Protocol Amount',auxP:'Recipients',auxB:'People',events:'events'},ja:{title:'最近の宝箱 / Portal',sub:'MC・メンバー向け読み取り専用投影ウィンドウ',empty:'宝箱データなし',portal:'Portal',portalIncomplete:'Portal（終了のみ）',box:'宝箱',total:'表示金額',legacy:'旧版互換',pool:'プロトコル金額',auxP:'受取人数',auxB:'人数',events:'イベント'}};
const qp=new URLSearchParams(location.search);let lang=localStorage.getItem('tlc_lang')||qp.get('lang')||'zh';if(!I[lang])lang='zh';const esc=x=>String(x??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));const tr=k=>I[lang][k]||k;const st=r=>(r&&r.structured)||{};const box=r=>st(r).envelope||st(r).treasure_box||{};const user=r=>st(r).user||{};const time=r=>{const s=r.captured_at||'';if(!s)return'—';const d=new Date(s);return Number.isFinite(d.getTime())?new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Tokyo',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(d):String(s).slice(0,19)};function groups(a){const m=new Map();for(const r of a){const b=box(r),id=String(b.envelope_id||''),k=id||String(r.msg_id||r.captured_at),hasMoney=[b.total_spend_coins,b.treasure_pool_coins,b.diamond_count].some(v=>v!==null&&v!==undefined&&v!==''&&Number(v)>0);let g=m.get(k);if(!g){g={id,events:[],r,complete:false};m.set(k,g)}g.events.push(r);g.complete=g.complete||b.complete===true||hasMoney;if(hasMoney||b.complete===true)g.r=r}return [...m.values()].sort((a,b)=>String(a.r.captured_at).localeCompare(String(b.r.captured_at))).slice(-8).reverse()}function render(a){document.documentElement.lang=lang==='ja'?'ja':lang==='en'?'en':'zh-CN';document.getElementById('title').textContent=tr('title');document.getElementById('sub').textContent=tr('sub');const rows=groups(a||[]);document.getElementById('empty').textContent=tr('empty');document.getElementById('empty').style.display=rows.length?'none':'block';document.getElementById('rows').innerHTML=rows.map(g=>{const r=g.r,b=box(r),u=user(r),biz=Number(b.business_type),portal=biz===4,protocol=(Number(b.diamond_count)>0?b.diamond_count:(Number(b.treasure_pool_coins)>0?b.treasure_pool_coins:null)),legacy=(portal&&Number(b.legacy_portal_total_coins)>0?b.legacy_portal_total_coins:null),amount=(legacy??protocol),pool=protocol,aux=(b.recipient_count??b.people_count),incomplete=!amount,uid=u.unique_id?('@'+u.unique_id):(u.display_id?('@'+u.display_id):(b.sender_name||u.nickname||u.user_id||'—')),nick=(u.nickname&&u.nickname!==uid)?u.nickname:'';return `<div class="card ${portal?'portal':''}"><div class="time">${esc(time(r))}<div class="nick">${esc(portal?(incomplete?tr('portalIncomplete'):tr('portal')):tr('box'))}</div></div><div class="who"><div class="uid">${esc(uid)}</div><div class="nick">${esc(nick)}</div></div><div class="val"><div class="k">${esc(tr('total'))}${legacy?` · ${esc(tr('legacy'))}`:''}</div><div class="v">${esc(amount??(lang==='zh'?'未知 ⚠':lang==='ja'?'不明 ⚠':'Unknown ⚠'))}</div></div><div class="val"><div class="k">${esc(tr('pool'))}</div><div class="v">${esc(pool??'—')}</div></div><div class="val extra"><div class="k">${esc(portal?tr('auxP'):tr('auxB'))}</div><div class="v">${esc(aux??'—')}</div></div></div>`}).join('')}async function load(){try{const r=await fetch('/api/treasures',{cache:'no-store'}),j=await r.json();render(j.records||[]);document.getElementById('status').textContent=new Date().toLocaleTimeString()}catch(e){document.getElementById('status').textContent=e.message}}window.addEventListener('storage',e=>{if(e.key==='tlc_lang'&&I[e.newValue]){lang=e.newValue;load()}});load();setInterval(load,1000);
</script></body></html>"""

def shutdown_this_instance():
    try:
        CTRL.stop()
        t = CTRL.thread
        if t and t.is_alive():
            t.join(timeout=15)
    except Exception:
        log_error(traceback.format_exc())
    try:
        if HTTPD is not None:
            HTTPD.shutdown()
    except Exception:
        log_error(traceback.format_exc())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body_json(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        qs = parse_qs(u.query)
        if p == '/mca':
            raw = (BASE/'mca.html').read_text(encoding='utf8').replace('__CONTROL__',CONTROL_TOKEN).encode('utf8')
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers(); self.wfile.write(raw); return
        if p.startswith('/api/mca/'):
            q={k:v[0] for k,v in qs.items()}
            try:
                if p=='/api/mca/overview': result=mca_history.overview(q)
                elif p=='/api/mca/job': result=mca_history.job_status()
                elif p=='/api/mca/files': result=mca_history.file_page(q)
                elif p=='/api/mca/user': result=mca_history.profile(q.get('uid',''),q.get('target',''))
                elif p=='/api/mca/evidence': result=mca_history.evidence(q['hash'],q.get('sheet',''),q.get('offset',0))
                else: self.send_json({'error':'not found'},404);return
                self.send_json(result)
            except Exception as exc:self.send_json({'error':str(exc)},400)
            return
        if p == '/avatar_ui.js':
            raw = (BASE / 'avatar_ui.js').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'application/javascript; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers(); self.wfile.write(raw); return
        if p == '/api/avatars':
            profiles = avatar_profiles.PROFILES.batch(qs.get('uid') or [])
            # Do not disclose absolute local file paths to the browser.
            for value in profiles.values():
                value.pop('path', None)
            self.send_json({'profiles': profiles}); return
        if p == '/api/avatar/image':
            data = avatar_profiles.PROFILES.image_bytes((qs.get('uid') or [''])[0])
            if data is None:
                self.send_response(404); self.send_header('Content-Length','0');self.end_headers();return
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers(); self.wfile.write(data); return
        if ui_preferences.get(self, p):
            return
        if report_routes.get(self, p, qs, CONTROL_TOKEN):
            return
        if history_routes.get(self, p, qs, DATA_ROOT):
            return
        if p in ('/audience', '/audience/user'):
            raw = ui_preferences.decorate(audience_ui.render(CONTROL_TOKEN)).replace(
                '</body>', '<script defer src="/avatar_ui.js"></script></body>').encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p.startswith('/api/audience/'):
            try:
                if p == '/api/audience/status':
                    self.send_json(dict(audience_analytics.snapshot_status(),mca=mca_history.ranking_status())); return
                if p == '/api/audience/overview':
                    self.send_json(audience_analytics.overview(
                        target=(qs.get('target') or [''])[0],
                        order=(qs.get('order') or ['confirmed_floor'])[0],
                        direction=(qs.get('direction') or ['desc'])[0],
                        page=(qs.get('page') or ['0'])[0],
                        size=(qs.get('size') or ['50'])[0],
                        q=(qs.get('q') or [''])[0],
                        group=(qs.get('group') or ['all'])[0])); return
                if p == '/api/audience/report':
                    self.send_json(audience_analytics.full_report(
                        (qs.get('uid') or [''])[0],
                        (qs.get('target') or [''])[0] or None)); return
                if p == '/api/audience/events':
                    self.send_json(audience_analytics.event_page(
                        (qs.get('uid') or [''])[0],
                        (qs.get('target') or [''])[0],
                        (qs.get('kind') or ['all'])[0],
                        (qs.get('session') or [''])[0],
                        (qs.get('cursor') or [''])[0],
                        (qs.get('limit') or ['50'])[0],
                        (qs.get('q') or [''])[0])); return
                if p == '/api/audience/event':
                    self.send_json(audience_analytics.event_detail(
                        (qs.get('id') or [''])[0])); return
                self.send_json({'error': 'unknown audience endpoint'}, 404)
            except Exception as exc:
                self.send_json({'error': str(exc)}, 400)
            return
        if p == "/member/window":
            raw = member_projection.window_html().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p == "/api/member/alert-history":
            self.send_json(member_alert_history.read(1000)); return
        if p == "/api/member/settings":
            settings=member_projection.get_settings()
            if settings.get('show_mca_activity') or settings.get('show_mca_object'):
                revision=mca_history.revision()
                settings=dict(settings,mca_revision=revision[1] if revision else None)
            self.send_json(settings); return
        if p == "/api/member/content-example":
            self.send_json(member_native_runtime.content_example());return
        if p == "/api/member/native/frame":
            self.send_json(member_projection.native_frame()); return
        if p == "/api/member/native/status":
            geometry=member_projection.get_settings()
            self.send_json({**member_projection.native_status(), 'feed':member_native_runtime.status(),
                            'geometry':{key:geometry[key] for key in ('window_width','window_height','display_scale')}}); return
        if p == "/api/member/feed":
            CTRL.update_gui_cache()
            with CTRL.lock:
                serial=CTRL.member_serial
                epoch=CTRL.member_epoch
                session=str(CTRL.session_dir or '')
                status=CTRL.status
                target=CTRL.target
                initial=('cursor' not in qs)
                try:
                    cursor=int((qs.get('cursor') or ['0'])[0])
                    old_epoch=int((qs.get('epoch') or ['0'])[0])
                except ValueError:
                    self.send_json({'error':'invalid cursor'},400);return
                rows=[] if initial else [dict(x) for x in CTRL.member_feed if x['seq']>cursor] if old_epoch==epoch else list(CTRL.member_feed)
                rows=rows[-160:]
                for row in rows:
                    if not row.get('target'):row['target']=target
            self.send_json({'cursor':serial,'epoch':epoch,'session':session,'target':target,
                            'status':status,'events':rows,'more_may_be_missing':len(rows)==160})
            return
        if p == "/api/member/profile":
            try:
                profile=history_database.member_visit_profile(
                    (qs.get('uid') or [''])[0],
                    (qs.get('target') or [''])[0] or None,
                    (qs.get('exclude_room') or [''])[0] or None,
                    (qs.get('exclude_session') or [''])[0] or None,
                    (qs.get('window_days') or ['30'])[0])
                self.send_json(mca_history.attach_prior(profile,(qs.get('uid') or [''])[0],(qs.get('target') or [''])[0],(qs.get('handle') or [''])[0]))
            except Exception as exc:
                self.send_json({'error':str(exc)},400)
            return
        if p == "/api/history_db/status":
            self.send_json(history_database.status()); return
        if p == "/api/history_db/events":
            try:
                self.send_json(history_database.user_events(
                    (qs.get('uid') or [''])[0],
                    (qs.get('target') or [''])[0] or None,
                    (qs.get('kind') or ['all'])[0],
                    (qs.get('session') or [''])[0] or None,
                    (qs.get('cursor') or [''])[0] or None,
                    (qs.get('limit') or ['40'])[0]))
            except Exception as e:
                self.send_json({'error':str(e)},400)
            return
        if p == "/api/history_db/user":
            try:
                uid=(qs.get('uid') or [''])[0]
                target=(qs.get('target') or [''])[0]
                room=(qs.get('exclude_room') or [''])[0]
                self.send_json(history_database.user_history(uid, target or None, room or None, limit=(qs.get('limit') or ['16'])[0]))
            except Exception as e:
                self.send_json({'error':str(e)},400)
            return
        if p == "/history":
            raw = ui_preferences.decorate(history_html()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p == "/api/history":
            self.send_json({"sessions": list_history_sessions()})
            return
        if p == "/api/history_bundle":
            try:
                sid = (qs.get("id") or [""])[0]
                rng = (qs.get("range") or ["all"])[0]
                bundle, _, _ = history_state_bundle(sid, rng)
                self.send_json(bundle)
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return
        if p == "/api/history_user":
            try:
                sid = (qs.get("id") or [""])[0]
                key = (qs.get("key") or [""])[0]
                _, _, _, ctrl, _, _ = load_history_controller(sid)
                user = ctrl.user_summary(key)
                if user is None: self.send_json({"error": "user not found"}, 404)
                else: self.send_json({"user": user})
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return
        if p == "/api/history_user_comments":
            try:
                sid = (qs.get("id") or [""])[0]
                key = (qs.get("key") or [""])[0]
                rng = (qs.get("range") or ["all"])[0]
                _, _, _, ctrl, _, reference_ts = load_history_controller(sid)
                self.send_json({"comments": ctrl.user_comments(key, rng, reference_ts)})
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return
        if p == "/":
            raw = ui_preferences.decorate(HTML.replace("__TLC_CONTROL_TOKEN__", CONTROL_TOKEN)).replace(
                '</body>', '<script defer src="/avatar_ui.js"></script></body>').encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p == "/gift_timer_window":
            raw = ui_preferences.decorate(gift_timer_window_html()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p == "/treasure_window":
            raw = ui_preferences.decorate(treasure_window_html()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if p == "/api/optional_sources":
            self.send_json(source_policy.optional_settings())
            return
        if p == "/api/storage":
            self.send_json(storage_view())
            return
        if p == "/api/auth":
            self.send_json(auth_view())
            return
        if p == "/api/auth/qr":
            self.send_json(auth_session.qr_status())
            return
        if p == "/api/treasures":
            self.send_json({"records": CTRL.treasure_data(), "count": len(CTRL.treasure_records)})
            return
        if p == "/api/tt_system":
            self.send_json({"records": CTRL.tiktok_system_data(), "count": len(CTRL.tt_system_records)})
            return
        if p == "/api/state":
            records, counts, truncated, invalid = CTRL.gui_data()
            moderation_counts = MODERATION_ENGINE.annotate_records(records)
            for rec in records:
                try:
                    st = rec.get("structured") if isinstance(rec, dict) else None
                    if not isinstance(st, dict): st = rec
                    if isinstance(st, dict) and st.get("type") == "gift" and isinstance(st.get("gift"), dict):
                        _, jp = gift_display_names(st["gift"])
                        if jp: st["gift"]["_display_name_ja"] = jp
                except Exception:
                    pass
            self.send_json({
                "state": CTRL.snapshot(), "instance_id": INSTANCE_ID, "gui_port": BOUND_PORT,
                "records": records, "counts": counts, "truncated": truncated, "recent_limit": RECENT_LIMIT,
                "invalid_clean_lines": invalid, "integrity": CTRL.integrity(), "summary": CTRL.dashboard_summary(),
                "process": CTRL.process_stats(), "storage": storage_view(),
                "moderation": MODERATION_ENGINE.status(), "moderation_counts": moderation_counts,
                "moderation_revision": MODERATION_ENGINE.revision,
            })
            return
        if p == "/api/gift_timer":
            CTRL.update_gui_cache()
            self.send_json(CTRL.timed_gift_view())
            return
        if p == "/api/analytics":
            CTRL.update_gui_cache()
            self.send_json(CTRL.analytics((qs.get("range") or ["all"])[0]))
            return
        if p == "/api/user_comments":
            CTRL.update_gui_cache()
            key = (qs.get("key") or [""])[0]
            rng = (qs.get("range") or ["all"])[0]
            self.send_json({"comments": CTRL.user_comments(key, rng)})
            return
        if p == "/api/user":
            CTRL.update_gui_cache()
            key = (qs.get("key") or [""])[0]
            user = CTRL.user_summary(key)
            if user is None:
                self.send_json({"error": "user not found"}, 404)
            else:
                self.send_json({"user": user})
            return
        if p == "/api/gift_catalog":
            self.send_json(gift_catalog_view())
            return
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        p = urlparse(self.path).path
        if ui_preferences.post(self, p):
            return
        if p.startswith('/api/reports/') and report_routes.post(self, p, DATA_ROOT, getattr(CTRL, 'session_dir', None), getattr(CTRL, 'target', ''), CONTROL_TOKEN, load_gift_name_map, APP_VERSION):
            return
        if history_routes.post(self, p, DATA_ROOT):
            return
        if p.startswith('/api/') and self.headers.get('X-TLC-Control-Token') != CONTROL_TOKEN:
            self.send_json({'error': 'control token missing or invalid; refresh this Collector page'}, 403)
            return
        try:
            if p == '/api/mca/accounts':
                self.send_json(mca_history.start_accounts());return
            if p == '/api/mca/choose':
                self.send_json(mca_history.choose(self.body_json()));return
            if p == '/api/mca/activity':
                self.send_json(mca_history.start_activity(self.body_json().get('room')));return
            if p == '/api/mca/scan':
                self.send_json(mca_history.start(self.body_json().get('root')));return
            if p == '/api/mca/link':
                self.send_json(mca_history.link(self.body_json()));return
            if p == '/api/optional_sources':
                data = self.body_json()
                self.send_json(source_policy.save_optional(data))
                return
            if p == '/api/member/native/open':
                launched=member_projection.start_native_overlay(self.server.server_address[1], CONTROL_TOKEN)
                if launched.get('ok'): member_native_runtime.start(CTRL)
                self.send_json(launched);return
            if p == '/api/member/native/close':
                member_native_runtime.stop()
                self.send_json(member_projection.stop_native_overlay());return
            if p == '/api/member/native/preview':
                if int(self.headers.get('Content-Length','0'))>16384:
                    self.send_json({'error':'preview too large'},413);return
                self.send_json(member_native_runtime.preview(self.body_json()));return
            if p == '/api/member/native/viewport':
                if int(self.headers.get('Content-Length','0')) > 256:
                    self.send_json({'error':'invalid viewport'},413);return
                body=self.body_json()
                try: self.send_json(member_native_runtime.set_viewport(body.get('width'),body.get('height')))
                except ValueError as exc:self.send_json({'error':str(exc)},400)
                return
            if p == '/api/member/native/positioning':
                body=self.body_json()
                self.send_json(member_native_runtime.set_positioning(body.get('enabled')));return
            if p == '/api/member/native/preview-clear':
                self.send_json(member_native_runtime.clear_preview());return
            if p == '/api/member/native/frame':
                if int(self.headers.get('Content-Length','0')) > 32768:
                    self.send_json({'error':'frame too large'},413);return
                self.send_json({'error':'legacy browser engine disabled; native runtime owns the member frame'},409);return
            if p == '/api/member/window-opacity':
                body=self.body_json()
                port=int(self.server.server_address[1])
                self.send_json(member_projection.set_popup_opacity(port,body.get('opacity')));return
            if p == '/api/member/settings':
                if int(self.headers.get('Content-Length','0'))>16384:
                    self.send_json({'error':'settings too large'},400);return
                saved=member_projection.save_settings(self.body_json())
                member_native_runtime.settings_changed()
                self.send_json(saved);return
            if p == "/api/history_db/config":
                if int(self.headers.get('Content-Length','0')) > 65536:
                    self.send_json({'error':'设置内容过长'},400); return
                self.send_json(history_database.configure(self.body_json())); return
            if p == '/api/audience/refresh':
                if audience_analytics.start_snapshot(force=True):
                    self.send_json({'started':True,'message':'全用户统计已提交，空闲时处理'})
                else:
                    self.send_json({'started':False,'message':'统计任务正在运行'},409)
                return
            if p == "/api/history_db/scan":
                if history_database.start_scan(): self.send_json({'ok':True,'message':'后台扫描已开始'})
                else: self.send_json({'ok':False,'message':'已有扫描正在运行'},409)
                return
            if p == "/api/history_db/visit":
                body=self.body_json()
                self.send_json(history_database.evaluate_visit(
                    body.get('user_id'),body.get('room_id'),body.get('target'),
                    body.get('user_level'),body.get('fan_level'),
                    session=body.get('collector_session_id') or str(CTRL.session_dir or '')))
                return
            if p == "/api/history_db/pickfolder":
                if os.name!='nt':
                    self.send_json({'error':'请手动填写路径；原生选择器仅支持 Windows'},400);return
                body=self.body_json()
                initial=str(body.get('initial') or '') if isinstance(body,dict) else ''
                if len(initial)>2048: initial=''
                # Explorer-style IFileOpenDialog(FOS_PICKFOLDERS) picker; WinForms
                # fallback is handled by the bundled PowerShell script itself.
                done=subprocess.run(['powershell.exe','-NoProfile','-STA',
                                     '-ExecutionPolicy','Bypass','-File',
                                     str(BASE/'PICK_FOLDER.ps1'),'-Initial',initial],
                                    stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120)
                if done.returncode:
                    self.send_json({'error':'文件夹选择器不可用'},500)
                else:
                    result=done.stdout.decode('utf-8-sig','replace').strip()
                    self.send_json({'path':result,'cancelled':not bool(result)})
                return
            if p == "/api/gift_timer/start":
                body = self.body_json()
                CTRL.update_gui_cache()
                self.send_json(CTRL.start_timed_gifts(body.get("duration_sec", 0)))
                return
            if p == "/api/gift_timer/stop":
                CTRL.update_gui_cache()
                self.send_json(CTRL.stop_timed_gifts())
                return
            if p == "/api/start":
                # Start the collector first so the Japanese catalog sync can
                # wait for a freshly captured TikTok gift index from this room.
                CTRL.start(self.body_json().get("target", ""))
                started, status = GIFT_SYNC.start_update("session_start")
                self.send_json({"ok": True, "gift_update_started": started, "gift_update": status}); return
            if p == "/api/stop":
                body = self.body_json()
                mode = str(body.get("mode") or "full")
                CTRL.stop(mode=mode); self.send_json({"ok": True, "mode": mode}); return
            if p == "/api/gift_catalog/update":
                started, status = GIFT_SYNC.start_update("manual")
                self.send_json({"ok": True, "started": started, "status": status}); return
            if p == "/api/auth/qr/start":
                if CTRL.thread and CTRL.thread.is_alive():
                    raise RuntimeError("cannot change TikTok authentication while collecting")
                body = self.body_json()
                snap = auth_session.start_qr_login(bool(body.get("acknowledged")))
                self.send_json({"ok": True, "qr": snap}); return
            if p == "/api/auth/qr/cancel":
                snap = auth_session.cancel_qr_login()
                self.send_json({"ok": True, "qr": snap}); return
            if p == "/api/auth":
                snap = apply_auth(self.body_json())
                self.send_json({"ok": True, **snap}); return
            if p == "/api/storage":
                body = self.body_json()
                snap = apply_data_root(body.get("path"), bool(body.get("use_default")))
                self.send_json({"ok": True, **snap}); return
            if p == "/api/shutdown":
                self.send_json({"ok": True, "instance_id": INSTANCE_ID}); threading.Thread(target=shutdown_this_instance, daemon=True).start(); return
            self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 400)


def _run_self_test():
    """Fast post-build smoke test. Must not open a browser or bind a port."""
    if str(APP_VERSION) != "3.25.2":
        raise RuntimeError(f"version mismatch: {APP_VERSION}")
    if not hasattr(core, "recover_portal_from_payload"):
        raise RuntimeError("portal recovery helper missing")
    eid = "selftest-portal-246"
    explicit = json.dumps({"envelope_id": eid, "business_type": 4, "diamond_count": 600, "people_count": 400}).encode("utf-8")
    rec = core.recover_portal_from_payload(explicit, eid)
    if not rec or int(rec.get("total_spend_coins") or 0) != 600 or int(rec.get("recipient_count") or 0) != 400:
        raise RuntimeError("portal amount/headcount semantics self-test failed")
    if int(rec.get("legacy_portal_total_coins") or 0) != 1000 or rec.get("legacy_portal_semantics") != "v2.21-v3.10_compat":
        raise RuntimeError("legacy Portal 600+400=1000 compatibility regression")
    if core.recover_portal_from_payload(json.dumps({"envelope_id": eid, "target": 1000}).encode("utf-8"), eid):
        raise RuntimeError("unsafe generic target numeric recovery accepted")
    return 0


def main():
    global BOUND_PORT, HTTPD
    if "--self-test" in sys.argv:
        try:
            return _run_self_test()
        except Exception:
            log_error(traceback.format_exc())
            return 2
    try:
        history_database.start_watcher()
        audience_analytics.start_watcher()
        mca_history.start_account_watcher()
        httpd = ThreadingHTTPServer((HOST, PORT), Handler)
        HTTPD = httpd
        BOUND_PORT = httpd.server_address[1]
        url = f"http://{HOST}:{BOUND_PORT}/"
        threading.Timer(0.5, lambda: webbrowser.open(url, new=1)).start()
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    except Exception:
        tb = traceback.format_exc(); log_error(tb)
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, tb[-3000:], f"TikTok LIVE Collector v{APP_VERSION} 启动失败", 0x10)
        except Exception:
            pass
    finally:
        try: member_native_runtime.stop()
        except Exception: pass
        try: member_projection.stop_native_overlay()
        except Exception: pass
        try: audience_analytics.shutdown()
        except Exception: pass
        try: history_database.shutdown()
        except Exception: pass
        try: CTRL.stop()
        except Exception: pass


if __name__ == "__main__":
    raise SystemExit(main() or 0)
