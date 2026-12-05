from __future__ import annotations

import os
import re
import threading
import unicodedata
from collections import OrderedDict
from queue import Empty, Queue
from typing import Any

# TikTok LIVE Collector v3.15.2 comment moderation black box.
# Design goals:
# - flags only; never blocks, hides, deletes, mutes, or bans
# - local classic filters are authoritative for availability
# - network helpers are best-effort and run off the GUI/collector path
# - every third-party dependency is optional at runtime

_GLIN_LANGUAGES = [
    "arabic", "chinese", "czech", "danish", "dutch", "english",
    "esperanto", "finnish", "french", "german", "hindi", "hungarian",
    "italian", "japanese", "korean", "norwegian", "persian", "polish",
    "portuguese", "russian", "spanish", "swedish", "thai", "turkish",
]

# Wiqaya 0.2.4 supported language codes. We don't blindly run all of them for
# every comment: script-aware groups reduce false positives while keeping very
# broad coverage.
_WIQAYA_LATIN = [
    "af", "az", "ca", "ceb", "cs", "cy", "da", "de", "en", "eo", "es",
    "et", "eu", "fi", "fil", "fr", "gd", "gl", "hr", "hu", "id", "is",
    "it", "kab", "la", "lt", "lv", "mi", "ms", "mt", "nl", "no", "pih",
    "piy", "pl", "pt", "ro", "rop", "sk", "sl", "sm", "sq", "sv",
    "tet", "tlh", "to", "tr", "uz", "vi", "yid", "zu",
]
_WIQAYA_ARABIC = ["ar", "fa"]
_WIQAYA_CYRILLIC = ["be", "bg", "mk", "mn", "ru", "sr", "uk"]
_WIQAYA_CJK = ["ja", "zh"]
_WIQAYA_HANGUL = ["ko"]
_WIQAYA_DEVANAGARI = ["hi", "mr"]
_WIQAYA_THAI = ["th"]
_WIQAYA_TAMIL = ["ta"]
_WIQAYA_TELUGU = ["te"]
_WIQAYA_ARMENIAN = ["hy"]
_WIQAYA_GREEK = ["el"]
_WIQAYA_MYANMAR = ["my"]
_WIQAYA_MALAYALAM = ["ml"]
_WIQAYA_KHMER = ["kh"]
_WIQAYA_AMHARIC = ["am"]

_RE_ARABIC = re.compile(r"[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff]")
_RE_CYRILLIC = re.compile(r"[\u0400-\u052f]")
_RE_HIRAKATA = re.compile(r"[\u3040-\u30ff]")
_RE_CJK = re.compile(r"[\u3400-\u9fff]")
_RE_HANGUL = re.compile(r"[\uac00-\ud7af]")
_RE_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_RE_THAI = re.compile(r"[\u0e00-\u0e7f]")
_RE_TAMIL = re.compile(r"[\u0b80-\u0bff]")
_RE_TELUGU = re.compile(r"[\u0c00-\u0c7f]")
_RE_ARMENIAN = re.compile(r"[\u0530-\u058f]")
_RE_GREEK = re.compile(r"[\u0370-\u03ff]")
_RE_MYANMAR = re.compile(r"[\u1000-\u109f]")
_RE_MALAYALAM = re.compile(r"[\u0d00-\u0d7f]")
_RE_KHMER = re.compile(r"[\u1780-\u17ff]")
_RE_ETHIOPIC = re.compile(r"[\u1200-\u137f]")
_RE_LATIN = re.compile(r"[A-Za-z\u00c0-\u024f]")

# Conservative phrase rules: these are not a complete semantic model; they only
# flag explicit death wishes / threats that classic profanity lists often miss.
_PHRASE_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("death_wish", re.compile(r"\b(?:go\s+die|drop\s+dead|hope\s+you\s+die|wish\s+you(?:\s+were)?\s+dead|kill\s+yourself)\b", re.I), "explicit death wish"),
    ("threat", re.compile(r"\b(?:i(?:'ll|\s+will|\s+am\s+going\s+to)\s+kill\s+you|we(?:'ll|\s+will)\s+kill\s+you)\b", re.I), "explicit threat"),
    ("death_wish", re.compile(r"(?:去死|滚去死|希望你死|祝你(?:早点)?死|愿你(?:早点)?死|死ね|死んで(?:くれ|ください)?|くたばれ)"), "CJK death wish"),
    ("threat", re.compile(r"(?:杀了你|殺了你|弄死你|宰了你|殺すぞ|殺してやる|ぶっ殺す)"), "CJK explicit threat"),
    ("death_wish", re.compile(r"\b(?:mu[eé]rete|ojal[aá]\s+(?:te\s+)?mueras|que\s+te\s+mueras)\b", re.I), "Spanish death wish"),
    ("threat", re.compile(r"\b(?:te\s+voy\s+a\s+matar|voy\s+a\s+matarte|te\s+matar[eé])\b", re.I), "Spanish explicit threat"),
    # Arabic: require both a divine/wish construction and a death/harm verb;
    # never flag Allah/الله on its own.
    ("death_wish", re.compile(r"(?:الله|اللهم).{0,28}(?:يموت|تموت|يقتلك|يهلكك|يميتك|الموت)"), "Arabic death-wish construction"),
    ("threat", re.compile(r"(?:سأقتلك|سوف\s+أقتلك|اقتلك|أقتلك)"), "Arabic explicit threat"),
    ("death_wish", re.compile(r"\b(?:сдохни|умри|чтоб\s+ты\s+сдох)\b", re.I), "Cyrillic death wish"),
    ("threat", re.compile(r"\b(?:я\s+тебя\s+убью|убью\s+тебя)\b", re.I), "Cyrillic explicit threat"),
]

# English rules are re-used after optional translation.
_TRANSLATED_RISK_RULES = _PHRASE_RULES[:2]


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = text.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    return " ".join(text.split()).strip()


def _candidate_wiqaya_languages(text: str) -> list[str]:
    langs: list[str] = []
    if _RE_ARABIC.search(text): langs += _WIQAYA_ARABIC
    if _RE_CYRILLIC.search(text): langs += _WIQAYA_CYRILLIC
    if _RE_HIRAKATA.search(text): langs += ["ja"]
    if _RE_CJK.search(text): langs += _WIQAYA_CJK
    if _RE_HANGUL.search(text): langs += _WIQAYA_HANGUL
    if _RE_DEVANAGARI.search(text): langs += _WIQAYA_DEVANAGARI
    if _RE_THAI.search(text): langs += _WIQAYA_THAI
    if _RE_TAMIL.search(text): langs += _WIQAYA_TAMIL
    if _RE_TELUGU.search(text): langs += _WIQAYA_TELUGU
    if _RE_ARMENIAN.search(text): langs += _WIQAYA_ARMENIAN
    if _RE_GREEK.search(text): langs += _WIQAYA_GREEK
    if _RE_MYANMAR.search(text): langs += _WIQAYA_MYANMAR
    if _RE_MALAYALAM.search(text): langs += _WIQAYA_MALAYALAM
    if _RE_KHMER.search(text): langs += _WIQAYA_KHMER
    if _RE_ETHIOPIC.search(text): langs += _WIQAYA_AMHARIC
    if _RE_LATIN.search(text): langs += _WIQAYA_LATIN
    # stable de-dupe
    return list(dict.fromkeys(langs))


def _should_translate(text: str) -> bool:
    # Translation is only an optional semantic supplement. Skip ordinary CJK and
    # plain ASCII text; local engines already handle those well.
    if not text or len(text) < 3 or len(text) > 500:
        return False
    if _RE_HIRAKATA.search(text) or _RE_HANGUL.search(text):
        return False
    if _RE_ARABIC.search(text) or _RE_CYRILLIC.search(text) or _RE_DEVANAGARI.search(text) or _RE_THAI.search(text):
        return True
    return any(ord(ch) > 127 for ch in text) and not _RE_CJK.search(text)


class ModerationEngine:
    def __init__(self, max_cache: int = 12000):
        self.max_cache = max_cache
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._online: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._revision = 0
        self._wiqaya_filters: dict[str, Any] = {}
        self._wiqaya_cls = None
        self._glin = None
        self._glin_error = ""
        self._wiqaya_error = ""
        self._online_error = ""
        self._queue: Queue[str] = Queue(maxsize=2000)
        self._queued: set[str] = set()
        self._online_thread_started = False
        self.online_enabled = os.environ.get("TLC_MODERATION_ONLINE", "1").strip().lower() not in {"0", "false", "off", "no"}
        self._init_local_engines()

    def _init_local_engines(self) -> None:
        try:
            from glin_profanity import Filter  # type: ignore
            try:
                self._glin = Filter({
                    "languages": _GLIN_LANGUAGES,
                    "case_sensitive": False,
                    "word_boundaries": True,
                    "severity_levels": True,
                    "allow_obfuscated_match": True,
                    "fuzzy_tolerance_level": 0.82,
                })
            except Exception:
                self._glin = Filter()
        except Exception as e:
            self._glin_error = f"{type(e).__name__}: {e}"
        try:
            from wiqaya import Wiqaya  # type: ignore
            self._wiqaya_cls = Wiqaya
        except Exception as e:
            self._wiqaya_error = f"{type(e).__name__}: {e}"

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": True,
                "mode": "flag-only",
                "glin": "ready" if self._glin is not None else "unavailable",
                "wiqaya": "ready" if self._wiqaya_cls is not None else "unavailable",
                "online": "best-effort-no-key" if self.online_enabled else "disabled",
                "glin_error": self._glin_error,
                "wiqaya_error": self._wiqaya_error,
                "online_error": self._online_error,
                "cache": len(self._cache),
                "online_cache": len(self._online),
                "revision": self._revision,
            }

    def _wiqaya(self, lang: str):
        if self._wiqaya_cls is None:
            return None
        if lang in self._wiqaya_filters:
            return self._wiqaya_filters[lang]
        try:
            inst = self._wiqaya_cls(lang=lang)
        except Exception:
            inst = None
        self._wiqaya_filters[lang] = inst
        return inst

    def _local_check_uncached(self, text: str) -> dict[str, Any]:
        labels: list[str] = []
        sources: list[str] = []
        matches: list[str] = []
        reasons: list[str] = []
        votes = 0
        hard = False

        for label, pattern, reason in _PHRASE_RULES:
            if pattern.search(text):
                labels.append(label)
                sources.append("collector-rules")
                reasons.append(reason)
                votes += 2
                hard = True

        if self._glin is not None:
            try:
                r = self._glin.check_profanity(text)
                if bool(r.get("contains_profanity")):
                    votes += 1
                    sources.append("glin")
                    labels.append("profanity")
                    for w in r.get("profane_words") or []:
                        sw = str(w)
                        if sw and sw not in matches:
                            matches.append(sw)
            except Exception as e:
                self._glin_error = f"{type(e).__name__}: {e}"

        wiqaya_hit_langs: list[str] = []
        if self._wiqaya_cls is not None:
            for lang in _candidate_wiqaya_languages(text):
                inst = self._wiqaya(lang)
                if inst is None:
                    continue
                try:
                    if bool(inst.is_profane(text)):
                        wiqaya_hit_langs.append(lang)
                except Exception:
                    continue
            if wiqaya_hit_langs:
                votes += 1
                sources.append("wiqaya")
                labels.append("profanity")
                reasons.append("dictionary:" + ",".join(wiqaya_hit_langs[:8]))

        sources = list(dict.fromkeys(sources))
        labels = list(dict.fromkeys(labels))
        flagged = bool(votes)
        if hard or votes >= 2:
            level, score = "high", 0.92 if hard else 0.86
        elif votes == 1:
            level, score = "medium", 0.68
        else:
            level, score = "none", 0.0
        return {
            "flagged": flagged,
            "level": level,
            "score": score,
            "labels": labels,
            "sources": sources,
            "matches": matches[:12],
            "reasons": reasons[:12],
            "votes": votes,
            "translation": "",
            "online_pending": False,
        }

    def _start_online_thread(self) -> None:
        if self._online_thread_started:
            return
        with self._lock:
            if self._online_thread_started:
                return
            self._online_thread_started = True
            threading.Thread(target=self._online_loop, name="moderation-online", daemon=True).start()

    def _submit_online(self, text: str) -> None:
        if not self.online_enabled or not _should_translate(text):
            return
        with self._lock:
            if text in self._online or text in self._queued:
                return
            self._queued.add(text)
        self._start_online_thread()
        try:
            self._queue.put_nowait(text)
        except Exception:
            with self._lock:
                self._queued.discard(text)

    def _online_loop(self) -> None:
        while True:
            try:
                text = self._queue.get(timeout=10)
            except Empty:
                continue
            result: dict[str, Any] = {"translation": "", "labels": [], "sources": [], "hard": False}
            try:
                translated = ""
                try:
                    from deep_translator import GoogleTranslator  # type: ignore
                    translated = str(GoogleTranslator(source="auto", target="en").translate(text) or "").strip()
                except Exception as e:
                    self._online_error = f"translate:{type(e).__name__}: {e}"
                if translated and translated.lower() != text.lower():
                    result["translation"] = translated[:600]
                    result["sources"].append("google-web-translate")
                    for label, pattern, _ in _TRANSLATED_RISK_RULES:
                        if pattern.search(translated):
                            result["labels"].append(label)
                            result["sources"].append("translated-rules")
                            result["hard"] = True
                    # Free/no-key remote second opinion. Never required for a result.
                    try:
                        import httpx
                        resp = httpx.get(
                            "https://www.purgomalum.com/service/containsprofanity",
                            params={"text": translated[:450]},
                            timeout=1.6,
                        )
                        if resp.status_code == 200 and resp.text.strip().lower() == "true":
                            result["labels"].append("profanity")
                            result["sources"].append("purgomalum")
                    except Exception:
                        pass
            except Exception as e:
                self._online_error = f"worker:{type(e).__name__}: {e}"
            finally:
                result["labels"] = list(dict.fromkeys(result.get("labels") or []))
                result["sources"] = list(dict.fromkeys(result.get("sources") or []))
                with self._lock:
                    self._online[text] = result
                    self._queued.discard(text)
                    # Only force a full comment-table re-render when the asynchronous
                    # supplement actually changes the visible flag state. Clean
                    # translations stay cached without creating GUI churn.
                    if result.get("labels"):
                        self._revision += 1
                self._queue.task_done()

    def check(self, raw_text: str) -> dict[str, Any]:
        text = _norm(raw_text)
        if not text:
            return {"flagged": False, "level": "none", "score": 0.0, "labels": [], "sources": [], "matches": [], "reasons": [], "votes": 0, "translation": "", "online_pending": False}
        with self._lock:
            cached = self._cache.get(text)
            if cached is not None:
                self._cache.move_to_end(text)
                base = dict(cached)
            else:
                base = None
        if base is None:
            base = self._local_check_uncached(text)
            with self._lock:
                self._cache[text] = dict(base)
                self._cache.move_to_end(text)
                while len(self._cache) > self.max_cache:
                    self._cache.popitem(last=False)

        # Online helpers only supplement; local high-confidence results don't need them.
        if not base.get("flagged"):
            self._submit_online(text)
        with self._lock:
            online = self._online.get(text)
            pending = text in self._queued
        if online:
            if online.get("translation"):
                base["translation"] = online["translation"]
            for k in ("labels", "sources"):
                base[k] = list(dict.fromkeys(list(base.get(k) or []) + list(online.get(k) or [])))
            if online.get("hard"):
                base["flagged"] = True
                base["level"] = "high"
                base["score"] = max(float(base.get("score") or 0), 0.90)
                base["votes"] = int(base.get("votes") or 0) + 2
            elif "purgomalum" in (online.get("sources") or []):
                base["flagged"] = True
                if base.get("level") == "none": base["level"] = "medium"
                base["score"] = max(float(base.get("score") or 0), 0.62)
                base["votes"] = int(base.get("votes") or 0) + 1
        base["online_pending"] = bool(pending)
        return base

    def annotate_records(self, records: list[dict[str, Any]]) -> dict[str, int]:
        flagged = high = medium = 0
        for rec in records:
            if not isinstance(rec, dict):
                continue
            st = rec.get("structured")
            if not isinstance(st, dict):
                st = rec
            kind = str(st.get("type") or rec.get("type") or "").lower()
            if kind != "comment":
                continue
            msg = str(st.get("message") or st.get("content") or "")
            result = self.check(msg)
            rec["_moderation"] = result
            if result.get("flagged"):
                flagged += 1
                if result.get("level") == "high": high += 1
                else: medium += 1
        return {"flagged": flagged, "high": high, "medium": medium}


ENGINE = ModerationEngine()
