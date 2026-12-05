from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

SOURCE_URL = "https://bettertok.app/tools/tiktok-gifts/region/ja-JP"
TIKTOK_GIFT_SOURCE = "https://webcast.tiktok.com/webcast/gift/list/"
FANATOMY_GIFTS_URL = "https://fanatomy.jp/gifts"
# BetterTok JA region now responds HTTP 410. Do not depend on it for the base catalog.

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/151 Safari/537.36 TikTokLiveCollector/2.22.0"
DETAIL_VERIFY_LIMIT = 600
DETAIL_WORKERS = 8
UNRESOLVED_DETAIL_LIMIT = 600
SESSION_DETAIL_VERIFY_LIMIT = 24
SESSION_UNRESOLVED_DETAIL_LIMIT = 0
CHECKPOINT_EVERY = 20
TRUSTED_SEED_PREFIXES = ("live studio", "manual")

# Larger number = more authoritative. A lower-confidence network result must
# never overwrite a higher-confidence name. This is deliberately conservative:
# missing Japanese is preferable to silently changing a known good name.
SOURCE_RANK = {
    "manual": 600,
    "live-studio": 550,
    "region-ja": 450,
    "tiktok-ja-locale": 500,
    "bundled": 400,
    "fanatomy-ja": 350,
    "community-seed": 325,
    "detail-ja": 300,
    "verified-generic": 250,
    "legacy": 100,
}
JP_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_json_write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        last = None
        for i in range(6):
            try:
                os.replace(tmp, path)
                return
            except Exception as e:
                last = e
                if i < 5:
                    time.sleep(0.04 * (i + 1))
        raise last or OSError("atomic replace failed")
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def load_json(path: Path, default):
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        return obj if isinstance(obj, dict) else default
    except Exception:
        return default


def _norm_spaces(text):
    return " ".join(str(text or "").replace("\xa0", " ").split()).strip()


def _slugify(text):
    """Approximate BetterTok's ASCII slugs from TikTok's canonical English names."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("&", " and ").replace("+", " plus ")
    s = s.replace("’", "'").replace("‘", "'")
    s = re.sub(r"['\"]", "", s)
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s


def _parse_int(v):
    try:
        return int(str(v).replace(",", "").strip())
    except Exception:
        return None


def _image_tokens(value):
    """Return stable 32-hex media tokens embedded in TikTok/BetterTok image URLs.

    BetterTok may wrap TikTok CDN URLs in optimizer/query URLs, so compare the
    embedded content token rather than the host/query string. A token match is
    accepted only when it identifies exactly one TikTok gift.
    """
    values = value if isinstance(value, (list, tuple, set)) else [value]
    out = set()
    for raw in values:
        if raw in (None, ""):
            continue
        s = str(raw)
        for _ in range(3):
            try:
                from urllib.parse import unquote
                dec = unquote(s)
            except Exception:
                dec = s
            for m in re.finditer(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", dec):
                out.add(m.group(0).lower())
            if dec == s:
                break
            s = dec
    return out


def _hint_image_tokens(raw):
    if not isinstance(raw, dict):
        return set()
    vals = []
    for key in ("image", "image_url", "icon_url"):
        v = raw.get(key)
        if v:
            vals.append(v)
    for key in ("images", "image_urls"):
        v = raw.get(key)
        if isinstance(v, (list, tuple, set)):
            vals.extend(v)
        elif v:
            vals.append(v)
    return _image_tokens(vals)


def _gids_by_image_tokens(tokens, hints, coins=None, title=None):
    """Return TikTok gift IDs sharing an exact media token, optionally filtered."""
    tokens = set(tokens or ())
    if not tokens or not hints:
        return []
    hits = []
    wanted_coins = _parse_int(coins)
    for gid, h in hints.items():
        if not isinstance(h, dict):
            continue
        ht = set(h.get("image_tokens") or ())
        if not (tokens & ht):
            continue
        hc = _parse_int(h.get("coins"))
        if wanted_coins is not None and hc is not None and wanted_coins != hc:
            continue
        hits.append(str(gid))
    hits = list(dict.fromkeys(hits))
    if title and len(hits) > 1:
        wanted = _slugify(title)
        titled = [gid for gid in hits if _slugify((hints.get(gid) or {}).get("en")) == wanted]
        if titled:
            hits = titled
    return hits


def _unique_gid_by_image_tokens(tokens, hints, coins=None, title=None):
    hits = _gids_by_image_tokens(tokens, hints, coins=coins, title=title)
    return hits[0] if len(hits) == 1 else ""


def _has_japanese(text):
    return bool(JP_RE.search(str(text or "")))


def _decode_jsonish_string(s):
    try:
        return json.loads('"' + s.replace('"', '\\"') + '"')
    except Exception:
        try:
            return bytes(s, "utf-8").decode("unicode_escape")
        except Exception:
            return s


def _fetch_html(url, timeout=6, max_bytes=10 * 1024 * 1024):
    req = Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.5,en;q=0.4",
        "Cache-Control": "no-cache",
    })
    with urlopen(req, timeout=timeout) as r:
        raw = r.read(max_bytes)
    return raw.decode("utf-8", "replace")


def _gift_icon_url(gift):
    """Only take URLs from this gift's image subtree, not unrelated metadata."""
    def walk(v, depth=0):
        if depth > 5:
            return ""
        if isinstance(v, str):
            return v if v.startswith(("https://", "http://")) else ""
        if isinstance(v, (tuple, list)):
            for item in v:
                hit = walk(item, depth + 1)
                if hit:
                    return hit
        if isinstance(v, dict):
            for key in ("url_list", "urls", "url", "image_url", "uri", "src"):
                hit = walk(v.get(key), depth + 1)
                if hit:
                    return hit
        return ""
    for key in ("image", "icon", "gift_image", "image_url", "icon_url"):
        result = walk(gift.get(key))
        if result:
            return result
    return ""


def _normalize_tiktok_gifts(data):
    """Public TikTok webcast gift/list data -> stable metadata indexed by gift ID.

    Never guess a gift ID from display name. Prices missing from the API are
    left None, not 0. A partial response must not replace a good cached index.
    """
    if not isinstance(data, dict):
        raise ValueError("TikTok gift list response is not an object")
    rows = data.get("gifts")
    if rows is None and isinstance(data.get("data"), dict):
        rows = data["data"].get("gifts")
    if not isinstance(rows, list):
        raise ValueError("TikTok gift list has no gifts array")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        gid = str(row.get("id") or row.get("gift_id") or "").strip()
        if not gid.isdigit():
            continue
        name = _norm_spaces(row.get("name") or row.get("gift_name") or "")
        if not name:
            continue
        coins = _parse_int(row.get("diamond_count"))
        if coins is not None and coins < 0:
            coins = None
        image = _gift_icon_url(row)
        result[gid] = {"gift_id": gid, "en": name, "coins": coins,
                       "image": image, "image_tokens": sorted(_image_tokens(image))}
    return result


def _fetch_tiktok_gifts_index():
    """Use the bundled TikTokLive client's maintained, unsigned gift-list route.

    No connection to any LIVE room, no second server and no signer quota.
    Isolated in the background gift updater, not the packet-capture thread.
    """
    from TikTokLive.client.web.web_client import TikTokWebClient
    async def load():
        web = TikTokWebClient(httpx_kwargs={"timeout": 12.0})
        try:
            web.headers["Accept-Language"] = "ja-JP,ja;q=0.9,en;q=0.6"
            data = await asyncio.wait_for(web.fetch_gift_list(), timeout=16.0)
            return _normalize_tiktok_gifts(data)
        finally:
            await web.close()
    return asyncio.run(load())


def _load_community_seed_aliases(base: Path, hints: dict):
    """Offline fallback from a small factual JA/EN/price reference list.

    NEVER trust name-only, coin-only or nonunique matching. This remains
    secondary to manual, actual TikTok locale and cached verified names.
    """
    path=Path(__file__).resolve().parent/'gift_ja_community_seed.json'
    doc=load_json(path,{})
    by_key={}
    for gid,row in hints.items():
        if not isinstance(row,dict) or not row.get('en'):continue
        n=_parse_int(row.get('coins'))
        if n is not None:by_key.setdefault((_slugify(row['en']),n),[]).append(str(gid))
    result={}
    for en,coins,jp in doc.get('names',[]):
        hits=by_key.get((_slugify(en),coins),[])
        if len(hits)!=1:continue
        gid=hits[0]
        if not _has_japanese(jp):continue
        result[gid]={"gift_id":gid,"name_ja":jp,"source":"community-seed",
              "source_url":doc.get('source'),"resolved_by":"unique-english+coins-offline-seed",
              "verified":False,"coins":coins}
    return result



def _fetch_tiktok_ja_names():
    """Try TikTok's Japan-locale gift list (separate request).

    Header alone is insufficient: the webcast client normally randomizes
    app_language/region; explicitly set both language & Japanese region params.
    TikTok is not guaranteed to honor locale for every gift. Only names that
    are *actually* Japanese script are considered localized aliases.
    """
    from TikTokLive.client.web.web_client import TikTokWebClient
    async def load():
        web=TikTokWebClient(httpx_kwargs={
            "timeout":12.0,
            "params":{"app_language":"ja","webcast_language":"ja",
                      "browser_language":"ja-JP","region":"JP",
                      "priority_region":"JP","tz_name":"Asia/Tokyo"}})
        try:
            web.headers['Accept-Language']='ja-JP,ja;q=0.9,en;q=0.4'
            response=await asyncio.wait_for(web.fetch_gift_list(),timeout=16.0)
            return _normalize_tiktok_gifts(response)
        finally:
            await web.close()
    return asyncio.run(load())


def _resolve_tiktok_locale_aliases(rows, hints):
    """Gift IDs and values must agree with the already accepted base index."""
    resolved={}
    if not isinstance(rows,dict):return resolved
    for gid, row in rows.items():
        base=hints.get(str(gid))
        if not isinstance(base,dict) or not isinstance(row,dict):continue
        name=_norm_spaces(row.get('en'))
        if not name or not _has_japanese(name):continue
        a=_parse_int(base.get('coins'));b=_parse_int(row.get('coins'))
        if a is not None and b is not None and a!=b:continue
        resolved[str(gid)]={"gift_id":str(gid),"name_ja":name,
             "source":"tiktok-ja-locale","source_url":TIKTOK_GIFT_SOURCE,
             "resolved_by":"exact-gift-id+price-jp-locale","verified":True,
             "verified_at":now_iso(),"coins":a}
    return resolved



class _FanatomyCatalogParser(HTMLParser):
    """Collect visible gift tiles, never parse large embedded page scripts.

    The fanatomy.jp/gifts site contains Japanese and English names and a
    historical coin price. It is an independent community source, NOT an
    authoritative Japanese TikTok localization service.
    """
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current = None
        self.depth = 0
        self.items = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        ad = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self.skip_depth += 1
        if tag == "a" and self.current is None:
            href = (ad.get("href") or "").strip()
            parsed = urlparse(urljoin(FANATOMY_GIFTS_URL, href))
            match = re.fullmatch(r"/gifts/([a-z0-9_-]+)", parsed.path.rstrip("/"), re.I)
            if parsed.netloc.lower() == "fanatomy.jp" and match:
                self.current = {"slug": match.group(1).lower(), "href": parsed.geturl(), "parts": [], "images": []}
                self.depth = 1
                return
        elif self.current and tag == "a":
            self.depth += 1
        if self.current and tag == "img":
            if ad.get("alt"):
                self.current["images"].append(str(ad["alt"]))

    def handle_data(self, data):
        if self.current and not self.skip_depth:
            t = _norm_spaces(data)
            if t:
                self.current["parts"].append(t)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript") and self.skip_depth:
            self.skip_depth -= 1
        if tag == "a" and self.current:
            self.depth -= 1
            if self.depth <= 0:
                self.items.append(self.current)
                self.current = None


def _japanese_name_from_fanatomy_parts(parts, en):
    """Safely extract only visible title text, not comments or alt color labels."""
    name = _norm_spaces(en)
    chunks = list(parts or [])
    # Locate the visible English title first and take the preceding Japanese
    # title. If the site flattens title text, split on exact English name.
    for i, raw in enumerate(chunks):
        if name and name.casefold() in raw.casefold():
            idx = raw.casefold().find(name.casefold())
            fragments = ([raw[:idx]] if idx else []) + chunks[max(0,i-3):i]
            for part in reversed(fragments):
                candidate = _norm_spaces(re.sub(r"^[^\w\u3040-\u30ff\u3400-\u9fff]+", "", part))
                if candidate and _has_japanese(candidate) and not re.search(r"コイン|英語名|価格|約\d",candidate):
                    return candidate[:100]
    return ""


def _resolve_fanatomy_aliases(html, hints):
    """Match (English title, historical coin price) to a UNIQUE current gift ID.

    Names, slugs or price alone must never silently assign an ID. Some gifts
    have duplicated display names or regional price variants. Ambiguities are
    left unresolved rather than poisoning the long-lived cache.
    """
    p = _FanatomyCatalogParser()
    p.feed(html)
    indices = {}
    for gid, row in hints.items():
        if not isinstance(row,dict) or not row.get('en'):
            continue
        price = _parse_int(row.get('coins'))
        if price is None:
            continue
        indices.setdefault((_slugify(row.get('en')), price), []).append(str(gid))
    result={};ambiguous=0;seen=set()
    for item in p.items:
        slug=item['slug'];parts=item['parts'];text=' '.join(parts)
        match=re.search(r"([\d,]+)\s*コイン",text)
        if not match:
            continue
        price=_parse_int(match.group(1))
        if price is None:
            continue
        # Slug is an English source title, not an ID. Enforce unique English
        # identity and verified current coin price. Never cross gift variants.
        matches=indices.get((slug,price),[])
        if len(matches)!=1:
            if len(matches)>1:ambiguous+=1
            continue
        gid=matches[0]
        if gid in seen:
            continue
        name=_japanese_name_from_fanatomy_parts(parts,hints[gid]['en'])
        if not name and item['images']:
            # Image alt is less reliable than visible title, so do not guess.
            continue
        if not name or name==hints[gid]['en']:
            continue
        result[gid]={"gift_id":gid,"name_ja":name,"source":"fanatomy-ja",
                     "source_url":item['href'],"resolved_by":"unique-english+coins",
                     "coins":price,"verified":False,"verified_at":now_iso()}
        seen.add(gid)
    return result, {"tiles":len(p.items),"matched":len(result),"ambiguous":ambiguous}




class _RegionGiftParser(HTMLParser):
    """Extract every gift card/link from BetterTok's ja-JP region page.

    Important: a URL suffix is NOT automatically a gift ID. Names such as
    happy-hat-26 and gamer-2025 legitimately end in numbers. Only /gift-12345
    is treated as a direct ID here; other slugs are resolved against TikTok's
    own gift catalog later.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current = None
        self.rows_by_href = {}

    def handle_starttag(self, tag, attrs):
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        tag = tag.lower()
        if tag == "a":
            href = ad.get("href", "")
            if "/tools/tiktok-gifts/" not in href:
                return
            if any(x in href for x in ("/region/", "/regions", "/all", "/tier-list")):
                return
            full = urljoin(SOURCE_URL, href)
            path = urlparse(full).path.rstrip("/")
            base = path.rsplit("/", 1)[-1]
            direct_gid = ""
            m = re.fullmatch(r"gift-(\d+)", base, flags=re.I)
            if m:
                direct_gid = m.group(1)
            self.current = {
                "href": full,
                "slug": base.lower(),
                "direct_gid": direct_gid,
                "text": [],
                "images": [],
            }
            return
        if self.current is not None and tag in ("img", "source"):
            for key in ("src", "data-src", "srcset"):
                v = ad.get(key)
                if v:
                    self.current["images"].append(v)

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"].append(data)

    def handle_endtag(self, tag):
        if tag.lower() != "a" or self.current is None:
            return
        row = self.current
        self.current = None
        text = _norm_spaces(" ".join(row.get("text") or []))
        if not text:
            return
        # Card label appears before the price. Keep it only as a card label;
        # global gifts can still be shown in English on the ja-JP region page.
        label = re.sub(r"^Exclusive\s*", "", text, flags=re.I)
        label = label.split("$", 1)[0].strip()
        if not label or len(label) > 160:
            return
        coins = None
        # Card text can collapse the USD price and coin amount together, e.g.
        # "$10.501,000 coins". Prefer the number after the 2-decimal USD price.
        m = re.search(r"\$[\d,]+\.\d{2}\s*([\d,]+)\s*coins?", text, flags=re.I)
        if not m:
            m = re.search(r"(?:^|[^\d.,])([\d,]+)\s*coins?", text, flags=re.I)
        if m:
            coins = _parse_int(m.group(1))
        row.update({"card_label": label, "coins": coins, "raw_text": text})
        href = row["href"]
        old = self.rows_by_href.get(href)
        # Prefer the anchor that actually contains price metadata.
        if old is None or (old.get("coins") is None and coins is not None):
            self.rows_by_href[href] = row

    @property
    def rows(self):
        return list(self.rows_by_href.values())


class _VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript", "svg"):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript", "svg") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if self.skip:
            return
        x = _norm_spaces(data)
        if x:
            self.chunks.append(x)


def _extract_expected_region_count(html):
    for pat in (
        r"All\s+Gifts\s+in\s+Japanese\s*\((\d{2,5})\)",
        r"(\d{2,5})\s+Gifts\s+Available",
        r'"total(?:Gifts|_gifts|Count)"\s*:\s*(\d{2,5})',
    ):
        m = re.search(pat, html, flags=re.I)
        if m:
            return int(m.group(1))
    return 0


def _extract_detail_gids(html):
    """Return every explicit gift-id field embedded in a detail page.

    Next.js pages can contain related gifts too, so callers must combine these
    IDs with page title/price/media identity and accept only one compatible ID.
    """
    pats = (
        r'"gift_id"\s*:\s*"?(\d{2,12})"?',
        r'"giftId"\s*:\s*"?(\d{2,12})"?',
        r'\bgift[_-]?id\s*[=:]\s*["\']?(\d{2,12})',
    )
    out = []
    seen = set()
    for pat in pats:
        for m in re.finditer(pat, html, flags=re.I):
            gid = m.group(1)
            if gid not in seen:
                seen.add(gid)
                out.append(gid)
    return out


def _extract_detail_gid(html):
    gids = _extract_detail_gids(html)
    return gids[0] if len(gids) == 1 else ""


def _strip_html_text(text):
    text = re.sub(r"<[^>]+>", " ", str(text or ""))
    return _norm_spaces(unescape(text))


def _extract_detail_identity(html):
    """Return conservative page identity hints from a BetterTok gift detail page."""
    title = ""
    m = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, flags=re.I | re.S)
    if m:
        title = _strip_html_text(m.group(1))
    if not title:
        m = re.search(r"<title\b[^>]*>(.*?)</title>", html, flags=re.I | re.S)
        if m:
            title = _strip_html_text(m.group(1))
            title = re.sub(r"\s+(?:Gift|TikTok Gift).*?$", "", title, flags=re.I).strip()
    coin_candidates = []
    seen = set()
    for pat in (
        r"([\d,]+)\s*coins?",
        r'"(?:coins|coin_count|diamond_count)"\s*:\s*"?([\d,]+)',
    ):
        for m in re.finditer(pat, html, flags=re.I):
            n = _parse_int(m.group(1))
            if n is not None and 0 <= n <= 10_000_000 and n not in seen:
                seen.add(n); coin_candidates.append(n)
                if len(coin_candidates) >= 12:
                    break
        if len(coin_candidates) >= 12:
            break
    return {"title": title, "coins": coin_candidates[0] if coin_candidates else None,
            "coin_candidates": coin_candidates}


def _source_rank(row):
    if not isinstance(row, dict) or not row.get("name_ja"):
        return 0
    src = (str(row.get("source") or "") + " " + str(row.get("source_url") or "")).lower()
    if "manual" in src or "override" in src:
        return SOURCE_RANK["manual"]
    if "live studio" in src:
        return SOURCE_RANK["live-studio"]
    if "region-ja" in src:
        return SOURCE_RANK["region-ja"]
    if "tiktok-ja-locale" in src:
        return SOURCE_RANK["tiktok-ja-locale"]
    if "bundled seed" in src or "bundled" in src:
        return SOURCE_RANK["bundled"]
    if "fanatomy-ja" in src:
        return SOURCE_RANK["fanatomy-ja"]
    if "community-seed" in src:
        return SOURCE_RANK["community-seed"]
    if "detail-ja" in src:
        return SOURCE_RANK["detail-ja"]
    if row.get("verified"):
        return SOURCE_RANK["verified-generic"]
    return SOURCE_RANK["legacy"]


def _merge_by_rank(existing, candidate):
    """Return (row, applied, conflict_ignored)."""
    if not existing:
        return candidate, True, False
    old_name = _norm_spaces(existing.get("name_ja"))
    new_name = _norm_spaces(candidate.get("name_ja"))
    if not new_name:
        return existing, False, False
    if old_name == new_name:
        # Preserve the more authoritative metadata, but allow harmless fields
        # (price/url/timestamp) to refresh when confidence is not lower.
        if _source_rank(candidate) >= _source_rank(existing):
            merged = dict(existing); merged.update(candidate)
            return merged, True, False
        return existing, False, False
    if _source_rank(candidate) < _source_rank(existing):
        return existing, False, True
    return candidate, True, False


def _extract_japan_name_from_detail(html):
    # Prefer the server-rendered "Other Languages" row. On the current
    # BetterTok detail page, the localized gift name is immediately before the
    # country label "Japan". Visible text is less likely than a large Next.js
    # payload to accidentally cross into a Similar Gifts object.
    p = _VisibleTextParser()
    try:
        p.feed(html)
    except Exception:
        pass
    chunks = p.chunks
    bad_prev = re.compile(
        r"^(?:Japan|Japanese|Other Languages|English|United States|Spain|Brazil|Portugal|France|Germany|Italy|Korea|Arabic|Turkey|Thailand|Vietnam|Indonesia|Russia)$",
        re.I,
    )
    for i, x in enumerate(chunks):
        if x.strip().lower() != "japan":
            continue
        for j in range(i - 1, max(-1, i - 5), -1):
            cand = _norm_spaces(chunks[j])
            if not cand or bad_prev.match(cand):
                continue
            if "$" in cand or re.search(r"\bcoins?\b", cand, re.I):
                continue
            if len(cand) > 120:
                continue
            return cand

    # Structured fallback: locale and name must be in the same flat JSON-ish
    # object. Do not use a broad ".{0,N}" bridge that can cross an adjacent
    # related-gift object.
    for mobj in re.finditer(r"\{[^{}]{1,1200}\}", html, flags=re.S):
        frag = mobj.group(0)
        if not re.search(
            r'"(?:locale|language|region)"\s*:\s*"ja-JP"', frag, flags=re.I
        ):
            continue
        m = re.search(
            r'"(?:name|gift_name|display_name)"\s*:\s*"((?:\\.|[^"\\]){1,160})"',
            frag,
            flags=re.I | re.S,
        )
        if not m:
            continue
        x = _norm_spaces(unescape(_decode_jsonish_string(m.group(1))))
        if x and len(x) <= 120 and not x.startswith(("http://", "https://")):
            return x
    return ""


def _hint_row(raw, gid):
    if not isinstance(raw, dict):
        return None
    en = raw.get("en") or raw.get("catalog_name") or raw.get("name") or raw.get("english") or ""
    coins = raw.get("coins")
    if coins in (None, ""):
        coins = raw.get("diamond_count")
    tokens = sorted(_hint_image_tokens(raw))
    return {
        "gift_id": str(gid),
        "en": _norm_spaces(en),
        "coins": _parse_int(coins),
        "image": raw.get("image") or raw.get("image_url") or "",
        "image_tokens": tokens,
    }


class GiftCatalogSync:
    def __init__(self, base: Path):
        self.base = Path(base)
        self.cache_path = self.base / "config" / "gift_catalog_ja_cache.json"
        self.meta_path = self.base / "config" / "gift_catalog_update_meta.json"
        self.override_path = self.base / "config" / "gift_names_ja_override.json"
        self.hints_path = self.base / "config" / "gift_catalog_tiktok_index.json"
        self.full_sync_flag_path = self.base / "config" / "gift_catalog_full_sync_once.flag"
        self.lock = threading.RLock()
        self.thread = None
        self.cache = self._load_cache()
        self.runtime_hints = {}
        self._cached_hint_file_stamp = None
        self._cached_hint_file_rows = {}
        self.meta = load_json(self.meta_path, {})
        # Recover cleanly if the previous process was closed mid-update.
        if self.meta.get("state") == "updating":
            self.meta["state"] = "interrupted"
            self.meta["last_error"] = "上次礼物目录更新因程序退出而中断；已保留最后一次成功缓存，可重新立即更新。"
        defaults = {
            "state": "idle", "source": TIKTOK_GIFT_SOURCE, "last_attempt": "", "last_success": "",
            "last_error": "", "cache_count": len(self.cache), "remote_count": 0, "added": 0,
            "changed": 0, "missing_preserved": 0, "trigger": "", "region_expected": 0,
            "region_links": 0, "resolved_count": 0, "unresolved_count": 0,
            "verified_this_run": 0, "verified_total": 0, "pending_verify": 0,
            "rejected_legacy": 0, "conflicts_ignored": 0,
            "unresolved_resolved_this_run": 0, "detail_identity_rejected": 0,
            "resolved_link_count": 0, "resolved_unique_gift_count": 0,
            "duplicate_alias_link_count": 0, "phase": "idle",
            "detail_total": 0, "detail_done": 0, "detail_ok": 0,
            "unresolved_detail_total": 0, "unresolved_detail_done": 0,
            "unresolved_detail_network_errors": 0,
            "verify_network_errors": 0,
            "hint_fresh": False, "hint_source": "",
            "ja_source": FANATOMY_GIFTS_URL, "ja_source_state": "not_checked",
            "ja_source_count": 0, "ja_matched_count": 0,
            "ja_ambiguous_count": 0, "ja_source_error": "",
        }
        for k, v in defaults.items():
            self.meta.setdefault(k, v)

    def _load_cache(self):
        d = load_json(self.cache_path, {})
        if isinstance(d.get("details_by_gift_id"), dict):
            raw = d["details_by_gift_id"]
        elif isinstance(d.get("by_gift_id"), dict):
            raw = d["by_gift_id"]
        else:
            raw = d
        out = {}
        for gid, v in raw.items():
            if isinstance(v, str):
                out[str(gid)] = {"gift_id": str(gid), "name_ja": v, "verified": False}
            elif isinstance(v, dict) and v.get("name_ja"):
                x = dict(v)
                x["gift_id"] = str(gid)
                out[str(gid)] = x
        return out

    def set_tiktok_hints(self, rows):
        """Provide current TikTok gift catalog hints without coupling sync to collector internals."""
        out = {}
        for gid, raw in (rows or {}).items():
            h = _hint_row(raw, gid)
            if h and h["gift_id"]:
                out[h["gift_id"]] = h
        if out:
            with self.lock:
                self.runtime_hints = out

    def _load_hints(self, wait_for_file=False):
        """Load TikTok's compact gift index.

        On session_start, prefer an index captured by the collector *after* this
        update attempt began. The GUI starts the sync and collector nearly
        together, so immediately accepting yesterday's file would make the
        one-shot full sync use stale gift IDs/images. If a fresh index does not
        arrive within ~20 seconds, fall back to the last readable index instead
        of failing the whole sync.
        """
        last_out = {}
        attempts = 9 if wait_for_file else 1
        with self.lock:
            attempt_iso = str(self.meta.get("last_attempt") or "")
        try:
            attempt_dt = datetime.fromisoformat(attempt_iso) if attempt_iso else None
        except Exception:
            attempt_dt = None

        for attempt in range(attempts):
            with self.lock:
                if self.runtime_hints:
                    self.meta["hint_fresh"] = True
                    self.meta["hint_source"] = "runtime"
                    self._save_meta_locked()
                    return dict(self.runtime_hints)

            d = load_json(self.hints_path, {})
            raw = d.get("by_gift_id") if isinstance(d.get("by_gift_id"), dict) else d
            out = {}
            for gid, row in (raw or {}).items():
                h = _hint_row(row, gid)
                if h and h["gift_id"]:
                    out[h["gift_id"]] = h
            if out:
                last_out = out
                if not wait_for_file:
                    with self.lock:
                        self.meta["hint_fresh"] = True
                        self.meta["hint_source"] = "file"
                        self._save_meta_locked()
                    return out
                captured = str(d.get("_captured_at") or "")
                try:
                    captured_dt = datetime.fromisoformat(captured) if captured else None
                except Exception:
                    captured_dt = None
                # Fresh runtime data is ideal. A freshly-written file is the
                # next-best structural signal. Allow two seconds of clock/order
                # skew between GUI and collector threads.
                if captured_dt is not None and attempt_dt is not None:
                    try:
                        if captured_dt.timestamp() >= attempt_dt.timestamp() - 2.0:
                            with self.lock:
                                self.meta["hint_fresh"] = True
                                self.meta["hint_source"] = "fresh-file"
                                self._save_meta_locked()
                            return out
                    except Exception:
                        pass

            if wait_for_file and attempt < attempts - 1:
                time.sleep(1.0)

        with self.lock:
            self.meta["hint_fresh"] = False
            self.meta["hint_source"] = "stale-file-fallback" if last_out else "none"
            self._save_meta_locked()
        return last_out

    def tiktok_rows(self):
        """Read the last TikTok base index without any writes on GUI polling."""
        with self.lock:
            if self.runtime_hints:
                return dict(self.runtime_hints)
            try:
                st = self.hints_path.stat()
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                return {}
            if stamp != self._cached_hint_file_stamp:
                doc = load_json(self.hints_path, {})
                raw = doc.get("by_gift_id") if isinstance(doc.get("by_gift_id"), dict) else doc
                self._cached_hint_file_rows = {
                    str(gid): hint for gid, r in (raw or {}).items()
                    if (hint := _hint_row(r, gid)) is not None
                }
                self._cached_hint_file_stamp = stamp
            return dict(self._cached_hint_file_rows)

    def names_by_id(self):
        with self.lock:
            return {gid: row.get("name_ja") for gid, row in self.cache.items() if row.get("name_ja")}

    def rows(self):
        with self.lock:
            return [dict(v) for _, v in sorted(self.cache.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 10**18)]

    def status(self):
        with self.lock:
            out = dict(self.meta)
            out["updating"] = bool(self.thread and self.thread.is_alive())
            out["tiktok_count"] = len(self.runtime_hints) or int(self.meta.get("hint_count") or 0)
            out["cache_count"] = max(len(self.cache), out["tiktok_count"])
            out["ja_total_count"] = sum(1 for row in self.cache.values() if row.get("name_ja"))
            return out

    def start_update(self, trigger="manual"):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return False, self.status()
            self.meta.update({"state": "updating", "trigger": trigger, "last_attempt": now_iso(), "last_error": ""})
            self._save_meta_locked()
            self.thread = threading.Thread(target=self._update_worker, args=(trigger,), daemon=True, name="gift-ja-sync")
            self.thread.start()
            return True, self.status()

    def _save_meta_locked(self):
        try:
            atomic_json_write(self.meta_path, self.meta)
        except Exception:
            pass

    @staticmethod
    def _indices(hints):
        by_slug = {}
        by_slug_coin = {}
        for gid, h in hints.items():
            slug = _slugify(h.get("en"))
            if not slug:
                continue
            by_slug.setdefault(slug, []).append(gid)
            by_slug_coin.setdefault((slug, h.get("coins")), []).append(gid)
        return by_slug, by_slug_coin

    @staticmethod
    def _resolve_card_gid(card, hints, by_slug, by_slug_coin, old_by_url):
        direct = str(card.get("direct_gid") or "")
        if direct:
            return direct, "gift-url"

        href = card.get("href") or ""
        slug = card.get("slug") or ""
        coins = _parse_int(card.get("coins"))
        label_slug = _slugify(card.get("card_label"))
        card_tokens = _image_tokens(card.get("images") or [])

        # Reuse old URL mappings only after checking current TikTok identity.
        if href in old_by_url:
            gid = str(old_by_url[href])
            h = hints.get(gid) if hints else None
            if not hints:
                h = None
            if h:
                hc = _parse_int(h.get("coins"))
                price_ok = coins is None or hc is None or coins == hc
                token_ok = bool(card_tokens & set(h.get("image_tokens") or ()))
                pair = by_slug_coin.get((label_slug, coins), []) if label_slug and coins is not None else []
                unique_name_price_ok = len(pair) == 1 and str(pair[0]) == gid
                if price_ok and (token_ok or unique_name_price_ok):
                    return gid, "cached-url"

        # Exact card image token. Filter by price before deciding uniqueness.
        image_gid = _unique_gid_by_image_tokens(card_tokens, hints, coins=coins)
        if image_gid:
            return image_gid, "card-image-token"

        # Numeric suffix is only a hint; TikTok must confirm name and price.
        m = re.search(r"-(\d{2,12})$", slug)
        if m:
            candidate = m.group(1)
            h = hints.get(candidate)
            if h:
                en_slug = _slugify(h.get("en"))
                stem = slug[:m.start()]
                hc = _parse_int(h.get("coins"))
                price_ok = coins is None or hc is None or coins == hc
                name_ok = en_slug in (slug, stem) or slug.startswith(en_slug + "-")
                if price_ok and name_ok:
                    return candidate, "validated-suffix"

        candidates = by_slug_coin.get((slug, coins), []) if coins is not None else []
        if len(candidates) == 1:
            return candidates[0], "slug+coins"
        candidates = by_slug.get(slug, [])
        if len(candidates) == 1:
            gid = candidates[0]
            h = hints.get(gid) or {}
            hc = _parse_int(h.get("coins"))
            if coins is None or hc is None or coins == hc:
                return gid, "slug"
        return "", "unresolved"

    @staticmethod
    def _trusted(row):
        # "Trusted" here means confirmed enough to preserve/skip repeated
        # detail fetching. Confidence rank still decides overwrite priority.
        return _source_rank(row) >= SOURCE_RANK["detail-ja"]

    def _verify_one(self, gid, card, hint=None):
        try:
            html = _fetch_html(card["href"], timeout=5.5, max_bytes=6 * 1024 * 1024)
            ident = _extract_detail_identity(html)
            hint = hint or {}
            expected_en = _norm_spaces(hint.get("en"))
            expected_coins = _parse_int(hint.get("coins"))
            card_coins = _parse_int(card.get("coins"))
            page_title = _norm_spaces(ident.get("title"))
            page_coin_candidates = [_parse_int(x) for x in (ident.get("coin_candidates") or [])]
            page_coin_candidates = [x for x in page_coin_candidates if x is not None]

            if card_coins is not None and expected_coins is not None and card_coins != expected_coins:
                return {"gid": gid, "ok": False, "error": f"card price mismatch: card={card_coins} tiktok={expected_coins}"}
            if expected_coins is not None and page_coin_candidates and expected_coins not in page_coin_candidates:
                return {"gid": gid, "ok": False, "error": f"detail coins mismatch: {page_coin_candidates[:6]}"}

            title_ok = (not expected_en or not page_title or _slugify(expected_en) == _slugify(page_title))
            card_tokens = _image_tokens(card.get("images") or [])
            hint_tokens = set(hint.get("image_tokens") or ())
            strong_image = bool(card_tokens and hint_tokens and (card_tokens & hint_tokens))
            if not title_ok and not strong_image:
                return {"gid": gid, "ok": False, "error": f"detail title mismatch: {page_title}"}

            name = _extract_japan_name_from_detail(html)
            if not name:
                return {"gid": gid, "ok": False, "error": "Japan name not found"}
            return {
                "gid": gid, "ok": True, "name_ja": name, "verified_at": now_iso(),
                "page_title": page_title,
                "page_coins": expected_coins if expected_coins is not None else (page_coin_candidates[0] if page_coin_candidates else None),
                "identity": "image+price" if strong_image else "title+price",
            }
        except Exception as e:
            return {"gid": gid, "ok": False, "error": f"{type(e).__name__}: {e}"}

    def _resolve_unresolved_one(self, card, hints, by_slug, by_slug_coin):
        """Resolve one region link only when independent identity fields agree."""
        try:
            html = _fetch_html(card["href"], timeout=5.5, max_bytes=6 * 1024 * 1024)
            ident = _extract_detail_identity(html)
            title = _norm_spaces(ident.get("title"))
            card_label = _norm_spaces(card.get("card_label"))
            card_coins = _parse_int(card.get("coins"))
            coin_candidates = [_parse_int(x) for x in (ident.get("coin_candidates") or [])]
            coin_candidates = [x for x in coin_candidates if x is not None]
            name_ja = _extract_japan_name_from_detail(html)
            card_tokens = _image_tokens(card.get("images") or [])

            def compatible(gid, require_title=True):
                h = hints.get(str(gid)) or {}
                if not h:
                    return False
                hc = _parse_int(h.get("coins"))
                if card_coins is not None and hc is not None and card_coins != hc:
                    return False
                if coin_candidates and hc is not None and hc not in coin_candidates:
                    return False
                if require_title and title and h.get("en") and _slugify(h.get("en")) != _slugify(title):
                    ht = set(h.get("image_tokens") or ())
                    if not (card_tokens & ht):
                        return False
                return True

            explicit = [gid for gid in _extract_detail_gids(html) if gid in hints and compatible(gid, require_title=True)]
            explicit = list(dict.fromkeys(explicit))
            if len(explicit) == 1:
                gid = explicit[0]
                return {
                    "ok": True, "gid": gid, "name_ja": _norm_spaces(name_ja),
                    "page_title": title, "page_coins": _parse_int((hints.get(gid) or {}).get("coins")),
                    "verified_at": now_iso(), "resolved_by": "detail-explicit-gift-id",
                }

            token_candidates = _gids_by_image_tokens(card_tokens, hints, coins=card_coins, title=title)
            token_candidates = [gid for gid in token_candidates if compatible(gid, require_title=False)]
            token_candidates = list(dict.fromkeys(token_candidates))
            if len(token_candidates) == 1:
                gid = token_candidates[0]
                return {
                    "ok": True, "gid": gid, "name_ja": _norm_spaces(name_ja),
                    "page_title": title, "page_coins": _parse_int((hints.get(gid) or {}).get("coins")),
                    "verified_at": now_iso(), "resolved_by": "detail-image-token",
                }

            if not title:
                return {"ok": False, "error": "detail title not found"}
            if card_label and _slugify(card_label) != _slugify(title):
                return {"ok": False, "error": f"card/detail title mismatch: {card_label} != {title}"}

            slug = _slugify(title)
            candidates = []
            if card_coins is not None:
                candidates = list(by_slug_coin.get((slug, card_coins), []))
            elif coin_candidates:
                for c in coin_candidates:
                    candidates.extend(by_slug_coin.get((slug, c), []))
                candidates = list(dict.fromkeys(candidates))
            if len(candidates) != 1:
                return {"ok": False, "error": "detail title+card-price ambiguous/unmatched"}
            gid = str(candidates[0])
            if not compatible(gid, require_title=True):
                return {"ok": False, "error": "detail identity conflict"}
            return {
                "ok": True, "gid": gid, "name_ja": _norm_spaces(name_ja),
                "page_title": title, "page_coins": _parse_int((hints.get(gid) or {}).get("coins")),
                "verified_at": now_iso(), "resolved_by": "detail-title+coins",
            }
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def _update_worker(self, trigger):
        """Refresh the base catalog via TikTok. JA aliases remain independent.

        BetterTok's old region route returns HTTP 410; its optional name
        enrichment is deliberately disabled until a verified new route exists.
        """
        try:
            with self.lock:
                self.meta.update({"phase": "fetch-tiktok-gifts", "source": TIKTOK_GIFT_SOURCE})
                self._save_meta_locked()
            # When collecting, prefer the index the capture thread already fetched.
            # Never block the capture thread on HTTP or an index refresh.
            current = self._load_hints(wait_for_file=(trigger == "session_start"))
            received = {}
            fetch_error = ""
            if trigger == "session_start" and len(current) >= 40 and self.meta.get("hint_fresh"):
                received = current
                source = "tiktok-live-session"
            else:
                try:
                    received = _fetch_tiktok_gifts_index()
                    if len(received) < 40 or (len(current) >= 40 and len(received) < len(current) * 0.60):
                        raise ValueError(f"TikTok gift list unexpectedly small: {len(received)} vs prior {len(current)}")
                    source = "tiktok-webcast"
                except Exception as exc:
                    received = {}  # Reject partial fetch; never overwrite a complete cached catalog.
                    fetch_error = f"{type(exc).__name__}: {exc}"
                    source = "tiktok-local-cache"
            if received:
                with self.lock:
                    self.runtime_hints = dict(received)
                # Save only a validated complete-ish result. Never destroy a
                # previously valid index with a partial network response.
                atomic_json_write(self.hints_path, {
                    "_schema": 1, "_captured_at": now_iso(),
                    "_gift_count": len(received), "_source": source,
                    "by_gift_id": received,
                })
                current = received
            elif not current:
                current = self._load_hints(wait_for_file=False)
            if len(current) < 40:
                raise RuntimeError("TikTok 礼物列表请求失败且无有效本地目录；" + (fetch_error or "没有足够的礼物记录"))
            # Higher priority: a second locale-scoped request to TikTok itself.
            # Japanese text must actually be returned; do not translate names.
            locale_error='';locale_matched=0;locale_applied=0
            try:
                with self.lock:
                    self.meta['phase']='fetch-tiktok-japan-locale'
                    self._save_meta_locked()
                locale_rows=_fetch_tiktok_ja_names()
                if len(locale_rows)<40:raise ValueError('Japan locale catalog unexpectedly small')
                locale_names=_resolve_tiktok_locale_aliases(locale_rows,current)
                locale_matched=len(locale_names)
                if locale_names:
                    with self.lock:
                        snapshot={gid:dict(row) for gid,row in self.cache.items()}
                    for gid,candidate in locale_names.items():
                        merged,applied,_=_merge_by_rank(snapshot.get(gid) or {},candidate)
                        if applied:snapshot[gid]=merged;locale_applied+=1
                    if locale_applied:
                        atomic_json_write(self.cache_path,{
                          '_schema':3,'_source':TIKTOK_GIFT_SOURCE,'_updated_at':now_iso(),
                          '_note':'ID-verified Japanese locale aliases + original source evidence',
                          'by_gift_id':{gid:r['name_ja'] for gid,r in snapshot.items() if r.get('name_ja')},
                          'details_by_gift_id':snapshot,
                        })
                        with self.lock:self.cache=snapshot
            except Exception as exc:
                locale_error=f'{type(exc).__name__}: {exc}'
            # Zero-network fallback: keep a small reviewed Japanese correspondence
            # table usable even if all third-party sites go away tomorrow.
            seed_applied=0
            seed_names=_load_community_seed_aliases(self.base,current)
            if seed_names:
                with self.lock:snapshot={gid:dict(row) for gid,row in self.cache.items()}
                for gid,candidate in seed_names.items():
                    merged,applied,_=_merge_by_rank(snapshot.get(gid) or {},candidate)
                    if applied:snapshot[gid]=merged;seed_applied+=1
                if seed_applied:
                    atomic_json_write(self.cache_path,{
                      '_schema':3,'_source':'bundled-community-aliases','_updated_at':now_iso(),
                      '_note':'Offline community JA alias seed; no claim of official localization',
                      'by_gift_id':{gid:r['name_ja'] for gid,r in snapshot.items() if r.get('name_ja')},
                      'details_by_gift_id':snapshot,
                    })
                    with self.lock:self.cache=snapshot
            # Community Japanese names are a separate, best-effort source.
            # The TikTok base catalog is already safe and persisted here.
            jp_error=''; jp_stats={'tiles':0,'matched':0,'ambiguous':0}; newly_applied=0
            try:
                with self.lock:
                    self.meta['phase']='fetch-ja-verified-community'
                    self._save_meta_locked()
                page = _fetch_html(FANATOMY_GIFTS_URL, timeout=8, max_bytes=4*1024*1024)
                aliases, jp_stats = _resolve_fanatomy_aliases(page,current)
                if jp_stats['tiles'] < 10:
                    raise ValueError('Japan gift source returned too few tiles')
                with self.lock:
                    old_cache={gid:dict(row) for gid,row in self.cache.items()}
                for gid, candidate in aliases.items():
                    merged, applied, ignored = _merge_by_rank(old_cache.get(gid) or {}, candidate)
                    if applied:
                        old_cache[gid]=merged
                        newly_applied+=1
                # Commit a whole, verified snapshot atomically, never replace
                # with a partial page or overwrite higher-confidence names.
                if newly_applied:
                    atomic_json_write(self.cache_path,{
                        '_schema':3,'_source':FANATOMY_GIFTS_URL,'_updated_at':now_iso(),
                        '_note':'Community JA display names; matched by unique English title and coin count, not claimed official.',
                        'by_gift_id':{gid:row['name_ja'] for gid,row in old_cache.items() if row.get('name_ja')},
                        'details_by_gift_id':old_cache,
                    })
                    with self.lock:self.cache=old_cache
            except Exception as exc:
                jp_error=f'{type(exc).__name__}: {exc}'
            with self.lock:
                old_success = self.meta.get("last_success") or ""
                self.meta.update({
                    "state": "warn" if fetch_error or jp_error else "ok",
                    "phase": "complete" if not fetch_error and not jp_error else "partial-fallback",
                    "source": TIKTOK_GIFT_SOURCE if not fetch_error else "local-tiktok-cache",
                    "catalog_source": source,
                    "last_success": now_iso() if not fetch_error else old_success,
                    "last_error": (
                        "官方礼物目录本次不可用，正在使用上次保存的 TikTok ID/价格/图片：" + fetch_error
                        if fetch_error else
                        ("日本语补充目录暂不可用，保留已有名称：" + jp_error
                         if jp_error else
                         "TikTok 基础目录正常；日本区接口匹配 " + str(locale_matched) + " 条日语名，社区图鉴匹配 " + str(jp_stats['matched']) + " 条别名。")
                    ),
                    "hint_count": len(current), "remote_count": len(received),
                    "resolved_count": len(current),
                    "region_links": 0, "region_expected": 0,
                    "unresolved_count": 0, "pending_verify": 0,
                    "verified_total": sum(1 for x in self.cache.values() if x.get("verified")),
                    "ja_locale_source_state": "error" if locale_error else "ok",
                    "ja_locale_source_error": locale_error,
                    "ja_locale_matched": locale_matched,
                    "ja_locale_new_names": locale_applied,
                    "ja_source": FANATOMY_GIFTS_URL,
                    "ja_source_state": "unavailable" if jp_error else "ok",
                    "ja_source_count": jp_stats['tiles'],
                    "ja_matched_count": jp_stats['matched'],
                    "ja_ambiguous_count": jp_stats['ambiguous'],
                    "ja_new_names": newly_applied,
                    "ja_seed_matched":len(seed_names),
                    "ja_seed_new_names":seed_applied,
                    "ja_source_error": jp_error,
                })
                self._save_meta_locked()
        except Exception as exc:
            with self.lock:
                self.meta.update({
                    "state": "error", "phase": "error", "source": TIKTOK_GIFT_SOURCE,
                    "last_error": f"{type(exc).__name__}: {exc}",
                })
                self._save_meta_locked()

    def _update_bettertok_worker_disabled(self, trigger):
        try:
            flag_requested = self.full_sync_flag_path.exists()
            full_run = trigger == "manual" or flag_requested
            with self.lock:
                self.meta.update({
                    "phase": "fetch-region",
                    "detail_total": 0, "detail_done": 0, "detail_ok": 0,
                })
                self._save_meta_locked()
            html = _fetch_html(SOURCE_URL, timeout=7, max_bytes=12 * 1024 * 1024)
            expected = _extract_expected_region_count(html)
            parser = _RegionGiftParser()
            parser.feed(html)
            cards = parser.rows
            region_links = len(cards)
            # BetterTok currently advertises 500+ Japanese gifts. We allow
            # layout changes, but reject obviously partial/error pages.
            floor = 100
            if expected:
                floor = max(100, int(expected * 0.70))
            if region_links < floor:
                raise RuntimeError(f"日本区目录链接解析数量异常：{region_links}（预期 {expected or 'unknown'}，安全下限 {floor}），已保留旧缓存")

            hints = self._load_hints(wait_for_file=(trigger == "session_start"))
            by_slug, by_slug_coin = self._indices(hints)
            with self.lock:
                old = {gid: dict(row) for gid, row in self.cache.items()}
            old_by_url = {
                str(row.get("source_url")): gid
                for gid, row in old.items()
                if str(row.get("source_url") or "").startswith("http")
            }

            resolved = {}
            unresolved = []
            for card in cards:
                gid, how = self._resolve_card_gid(card, hints, by_slug, by_slug_coin, old_by_url)
                if not gid:
                    unresolved.append(card)
                    continue
                x = dict(card)
                x["gift_id"] = str(gid)
                x["resolved_by"] = how
                # Duplicate cards can exist; prefer a row with a price.
                prev = resolved.get(str(gid))
                if prev is None or (prev.get("coins") is None and x.get("coins") is not None):
                    resolved[str(gid)] = x

            # A small second pass can resolve region links whose URL slug differs
            # from TikTok's current English canonical name. It uses the detail
            # page's own H1 + coin price and still requires a unique TikTok hint.
            unresolved_resolved_this_run = 0
            unresolved_recovered_links = 0
            unresolved_detail_network_errors = 0
            if unresolved and hints:
                unresolved_limit = UNRESOLVED_DETAIL_LIMIT if full_run else SESSION_UNRESOLVED_DETAIL_LIMIT
                batch = unresolved[:unresolved_limit]
                recovered_hrefs = set()
                with self.lock:
                    self.meta.update({
                        "phase": "resolve-links",
                        "unresolved_detail_total": len(batch),
                        "unresolved_detail_done": 0,
                    })
                    self._save_meta_locked()
                resolve_done = 0
                with ThreadPoolExecutor(max_workers=DETAIL_WORKERS, thread_name_prefix="gift-ja-resolve") as pool:
                    futs = {pool.submit(self._resolve_unresolved_one, card, hints, by_slug, by_slug_coin): card for card in batch}
                    for fut in as_completed(futs):
                        card = futs[fut]
                        resolve_done += 1
                        try:
                            result = fut.result()
                        except Exception as e:
                            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                        if result.get("ok"):
                            gid = str(result.get("gid") or "")
                            if gid:
                                x = dict(card)
                                x.update({
                                    "gift_id": gid,
                                    "resolved_by": result.get("resolved_by") or "detail-title+coins",
                                    "detail_name_ja": result.get("name_ja") or "",
                                    "detail_verified_at": result.get("verified_at") or now_iso(),
                                })
                                recovered_hrefs.add(card.get("href"))
                                unresolved_recovered_links += 1
                                if gid not in resolved:
                                    resolved[gid] = x
                                    unresolved_resolved_this_run += 1
                        else:
                            err = str(result.get("error") or "").lower()
                            if any(tok in err for tok in (
                                "timeout", "timed out", "urlerror", "httperror",
                                "connection", "remote end", "temporary failure",
                                "name or service not known", "getaddrinfo",
                            )):
                                unresolved_detail_network_errors += 1
                        if resolve_done % CHECKPOINT_EVERY == 0 or resolve_done == len(batch):
                            with self.lock:
                                self.meta.update({
                                    "phase": "resolve-links",
                                    "unresolved_detail_done": resolve_done,
                                    "unresolved_resolved_this_run": unresolved_resolved_this_run,
                                    "unresolved_recovered_link_count": unresolved_recovered_links,
                                    "unresolved_detail_network_errors": unresolved_detail_network_errors,
                                })
                                self._save_meta_locked()
                unresolved = [c for c in unresolved if c.get("href") not in recovered_hrefs]

            # Persist the current region-link identity result for exact auditing.
            try:
                debug_path = self.base / "config" / "gift_catalog_region_bridge.json"
                atomic_json_write(debug_path, {
                    "_schema": 1,
                    "_updated_at": now_iso(),
                    "region_links": region_links,
                    "resolved_link_count": region_links - len(unresolved),
                    "resolved_unique_gift_count": len(resolved),
                    "duplicate_alias_link_count": max(0, (region_links - len(unresolved)) - len(resolved)),
                    "resolved_count": len(resolved),
                    "unresolved_count": len(unresolved),
                    "resolved": {gid: {
                        "gift_id": gid,
                        "href": row.get("href"),
                        "slug": row.get("slug"),
                        "card_label": row.get("card_label"),
                        "coins": row.get("coins"),
                        "images": row.get("images") or [],
                        "resolved_by": row.get("resolved_by"),
                        "detail_name_ja": row.get("detail_name_ja") or "",
                    } for gid, row in resolved.items()},
                    "unresolved": [{
                        "href": row.get("href"),
                        "slug": row.get("slug"),
                        "card_label": row.get("card_label"),
                        "coins": row.get("coins"),
                        "images": row.get("images") or [],
                    } for row in unresolved],
                })
            except Exception:
                pass

            merged = dict(old)
            rejected_legacy = 0
            added = 0
            changed = 0
            conflicts_ignored = 0
            detail_identity_rejected = 0

            def save_cache_checkpoint(phase):
                payload = {
                    "_schema": 2,
                    "_source": SOURCE_URL,
                    "_updated_at": now_iso(),
                    "_checkpoint_phase": phase,
                    "_note": "Confidence-ranked Japanese catalog. Exact/validated identity only; incomplete updates are checkpointed safely.",
                    "by_gift_id": {gid: row.get("name_ja") for gid, row in merged.items() if row.get("name_ja")},
                    "details_by_gift_id": merged,
                }
                atomic_json_write(self.cache_path, payload)
                with self.lock:
                    self.cache = {gid: dict(row) for gid, row in merged.items()}
                    self.meta.update({"phase": phase, "cache_count": len(merged)})
                    self._save_meta_locked()

            # Remove only demonstrably unsafe legacy BetterTok guesses from
            # previous v2.18.x caches. Trusted LIVE Studio seeds are preserved.
            for gid, row in list(merged.items()):
                src = str(row.get("source_url") or "")
                h = hints.get(gid) or {}
                if src.startswith("https://bettertok.app/") and h:
                    old_coins = _parse_int(row.get("coins"))
                    current_coins = _parse_int(h.get("coins"))
                    if old_coins is not None and current_coins is not None and old_coins != current_coins:
                        merged.pop(gid, None)
                        rejected_legacy += 1
                        continue
                if self._trusted(row):
                    continue
                if src.startswith("https://bettertok.app/"):
                    name = _norm_spaces(row.get("name_ja"))
                    # v2.18.0/1 treated Latin card labels from the ja-JP region
                    # page as Japanese and also trusted numeric slug suffixes.
                    # Neither is safe. Re-verify all such legacy Latin rows.
                    if name and (not _has_japanese(name) or (h and name.casefold() == _norm_spaces(h.get("en")).casefold())):
                        merged.pop(gid, None)
                        rejected_legacy += 1

            verify_queue = []
            for gid, card in resolved.items():
                oldrow = merged.get(gid) or {}
                label = _norm_spaces(card.get("card_label"))
                # Japanese-script labels on the Japanese region page are useful
                # immediately (especially JP-exclusive gifts). Latin labels are
                # NOT treated as Japanese until the individual gift page says
                # what the Japan name is.
                if _has_japanese(label):
                    newrow = dict(oldrow)
                    newrow.update({
                        "gift_id": gid,
                        "name_ja": label,
                        "coins": card.get("coins"),
                        "source_url": card.get("href"),
                        "source": "bettertok-region-ja",
                        "resolved_by": card.get("resolved_by"),
                        "verified": bool(oldrow.get("verified")),
                    })
                    before = merged.get(gid) or {}
                    chosen, applied, conflict = _merge_by_rank(before, newrow)
                    if conflict:
                        conflicts_ignored += 1
                    if applied:
                        if gid not in merged:
                            added += 1
                        elif (before.get("name_ja") or "") != (chosen.get("name_ja") or ""):
                            changed += 1
                        merged[gid] = chosen
                    continue
                recovered_name = _norm_spaces(card.get("detail_name_ja"))
                if recovered_name:
                    before = merged.get(gid) or {}
                    candidate = {
                        **before,
                        "gift_id": gid, "name_ja": recovered_name,
                        "coins": card.get("coins"), "source_url": card.get("href"),
                        "source": "bettertok-detail-ja", "resolved_by": card.get("resolved_by"),
                        "verified": True, "verified_at": card.get("detail_verified_at") or now_iso(),
                    }
                    chosen, applied, conflict = _merge_by_rank(before, candidate)
                    if conflict:
                        conflicts_ignored += 1
                    if applied:
                        if gid not in merged:
                            added += 1
                        elif (before.get("name_ja") or "") != (chosen.get("name_ja") or ""):
                            changed += 1
                        merged[gid] = chosen
                    oldrow = merged.get(gid) or oldrow
                if not self._trusted(oldrow):
                    verify_queue.append((gid, card))

            # Persist all safe Japanese-card labels and already-resolved detail
            # names BEFORE the slower global-detail crawl. Closing the app now
            # no longer throws away this progress.
            save_cache_checkpoint("region-merged")

            # Verify a bounded batch of global/Latin-named gifts from their
            # detail pages. This keeps session-start traffic light and lets the
            # cache improve incrementally; manual Update continues the backlog.
            verify_limit = DETAIL_VERIFY_LIMIT if full_run else SESSION_DETAIL_VERIFY_LIMIT
            verify_queue = verify_queue[:verify_limit]
            verified_this_run = 0
            verify_errors = 0
            verify_network_errors = 0
            detail_done = 0
            if verify_queue:
                with self.lock:
                    self.meta.update({
                        "phase": "verify-details",
                        "detail_total": len(verify_queue),
                        "detail_done": 0,
                        "detail_ok": 0,
                    })
                    self._save_meta_locked()
                with ThreadPoolExecutor(max_workers=DETAIL_WORKERS, thread_name_prefix="gift-ja-detail") as pool:
                    futs = {pool.submit(self._verify_one, gid, card, hints.get(gid) or {}): (gid, card) for gid, card in verify_queue}
                    for fut in as_completed(futs):
                        gid, card = futs[fut]
                        detail_done += 1
                        try:
                            result = fut.result()
                        except Exception:
                            result = {"ok": False, "error": "worker exception"}
                        if not result.get("ok"):
                            verify_errors += 1
                            err = str(result.get("error") or "").lower()
                            if any(tok in err for tok in (
                                "timeout", "timed out", "urlerror", "httperror",
                                "connection", "remote end", "temporary failure",
                                "name or service not known", "getaddrinfo",
                            )):
                                verify_network_errors += 1
                            if "mismatch" in err or "conflict" in err:
                                detail_identity_rejected += 1
                        else:
                            name = _norm_spaces(result.get("name_ja"))
                            if not name:
                                verify_errors += 1
                            else:
                                before = merged.get(gid) or {}
                                newrow = {
                                    **before,
                                    "gift_id": gid,
                                    "name_ja": name,
                                    "coins": card.get("coins"),
                                    "source_url": card.get("href"),
                                    "source": "bettertok-detail-ja",
                                    "resolved_by": card.get("resolved_by"),
                                    "verified": True,
                                    "verified_at": result.get("verified_at") or now_iso(),
                                    "identity": result.get("identity") or "",
                                }
                                chosen, applied, conflict = _merge_by_rank(before, newrow)
                                if conflict:
                                    conflicts_ignored += 1
                                if applied:
                                    if gid not in merged:
                                        added += 1
                                    elif (before.get("name_ja") or "") != (chosen.get("name_ja") or ""):
                                        changed += 1
                                    merged[gid] = chosen
                                verified_this_run += 1

                        if detail_done % CHECKPOINT_EVERY == 0 or detail_done == len(verify_queue):
                            save_cache_checkpoint("verify-details")
                            with self.lock:
                                self.meta.update({
                                    "detail_total": len(verify_queue),
                                    "detail_done": detail_done,
                                    "detail_ok": verified_this_run,
                                    "verify_errors": verify_errors,
                                    "verify_network_errors": verify_network_errors,
                                    "detail_identity_rejected": detail_identity_rejected,
                                })
                                self._save_meta_locked()

            # Count how many resolved rows still need detail verification.
            pending_verify = 0
            for gid, card in resolved.items():
                label = _norm_spaces(card.get("card_label"))
                row = merged.get(gid) or {}
                if not _has_japanese(label) and not row.get("name_ja"):
                    pending_verify += 1

            verified_total = sum(1 for row in merged.values() if _source_rank(row) >= SOURCE_RANK["detail-ja"])
            missing = sum(1 for gid in old if gid not in resolved)
            payload = {
                "_schema": 2,
                "_source": SOURCE_URL,
                "_updated_at": now_iso(),
                "_checkpoint_phase": "complete",
                "_note": "Confidence-ranked Japanese catalog. Exact/validated identity only; incomplete updates are checkpointed safely.",
                "by_gift_id": {gid: row.get("name_ja") for gid, row in merged.items() if row.get("name_ja")},
                "details_by_gift_id": merged,
            }
            atomic_json_write(self.cache_path, payload)

            state = "ok"
            warnings = []
            if unresolved:
                warnings.append(f"{len(unresolved)} 个日本区链接暂未能可靠映射 gift_id")
            if pending_verify:
                warnings.append(f"{pending_verify} 个已映射礼物等待逐项确认日本名")
            if verify_errors:
                warnings.append(f"{verify_errors} 个详情页本轮未确认")
            if detail_identity_rejected:
                warnings.append(f"{detail_identity_rejected} 个详情页因身份不一致被拒绝")
            if conflicts_ignored:
                warnings.append(f"{conflicts_ignored} 个低可信名称冲突已忽略")
            if expected and region_links < expected:
                warnings.append(f"日本区页面声明 {expected}，本轮发现 {region_links} 个礼物链接")
            if warnings:
                state = "warn"

            with self.lock:
                self.cache = merged
                self.meta.update({
                    "state": state,
                    "trigger": trigger,
                    "last_success": now_iso(),
                    "last_error": "；".join(warnings),
                    "remote_count": len(resolved),
                    "cache_count": len(merged),
                    "added": added,
                    "changed": changed,
                    "missing_preserved": missing,
                    "source": SOURCE_URL,
                    "region_expected": expected,
                    "region_links": region_links,
                    "resolved_link_count": region_links - len(unresolved),
                    "resolved_unique_gift_count": len(resolved),
                    "duplicate_alias_link_count": max(0, (region_links - len(unresolved)) - len(resolved)),
                    "resolved_count": len(resolved),
                    "unresolved_count": len(unresolved),
                    "phase": "complete",
                    "detail_total": len(verify_queue),
                    "detail_done": detail_done,
                    "detail_ok": verified_this_run,
                    "verified_this_run": verified_this_run,
                    "verified_total": verified_total,
                    "pending_verify": pending_verify,
                    "rejected_legacy": rejected_legacy,
                    "conflicts_ignored": conflicts_ignored,
                    "unresolved_resolved_this_run": unresolved_resolved_this_run,
                    "unresolved_detail_network_errors": unresolved_detail_network_errors,
                    "detail_identity_rejected": detail_identity_rejected,
                    "verify_errors": verify_errors,
                    "verify_network_errors": verify_network_errors,
                    "hint_count": len(hints),
                })
                self._save_meta_locked()
            # Clear the one-shot full-sync flag only when the detail crawl
            # substantially succeeded. A broad network outage should retry on
            # the next launch instead of silently downgrading to small batches.
            verify_network_or_broad_failure = bool(
                verify_queue and verify_network_errors >= max(
                    10, int(len(verify_queue) * 0.35)
                )
            )
            resolve_network_failure = bool(
                full_run and unresolved_detail_network_errors >= max(
                    10, int(max(1, self.meta.get("unresolved_detail_total") or 0) * 0.35)
                )
            )
            stale_hint_retry = bool(
                flag_requested and not bool(self.meta.get("hint_fresh"))
            )
            full_sync_retry = bool(
                full_run and (
                    verify_network_or_broad_failure or
                    resolve_network_failure or
                    stale_hint_retry
                )
            )
            if full_run and not full_sync_retry:
                try:
                    self.full_sync_flag_path.unlink(missing_ok=True)
                except Exception:
                    pass
            with self.lock:
                self.meta["full_sync_pending"] = bool(
                    self.full_sync_flag_path.exists()
                )
                self._save_meta_locked()
        except Exception as e:
            with self.lock:
                self.meta.update({
                    "state": "error",
                    "phase": "error",
                    "trigger": trigger,
                    "last_error": f"{type(e).__name__}: {e}",
                    "cache_count": len(self.cache),
                    "source": SOURCE_URL,
                })
                self._save_meta_locked()


def load_override_map(path: Path):
    d = load_json(path, {})
    return d.get("by_gift_id", {}) if isinstance(d.get("by_gift_id"), dict) else {}
