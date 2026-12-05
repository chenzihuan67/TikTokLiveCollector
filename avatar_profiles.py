"""Low-priority, UID-keyed *current* avatar state shared by browser and native overlay.

Never fetches TikTok profile pages. Network I/O, image decoding, and SQLite
writes are isolated from the canonical event/OBS hot paths. The latest URL wins;
missing avatar fields never delete an observed one. Historical image versions are
intentionally NOT retained. Access to local avatars is via this module only.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
import hashlib
import json
import os
import queue
import sqlite3
import threading
import time

BASE = Path(__file__).resolve().parent
STORAGE = BASE / 'config' / 'avatars'
DATABASE = BASE / 'config' / 'avatar_profiles.sqlite3'
ALLOWED_CDNS = ('tiktokcdn.com', 'tiktokcdn-us.com', 'tiktokcdn-eu.com',
                'tiktokcdnv.com', 'byteimg.com', 'ibyteimg.com', 'muscdn.com')
MAX_REMOTE_BYTES = 1_500_000
MAX_DIMENSION = 192
MAX_CACHE_BYTES = 256 * 1024 * 1024
MAX_CACHE_FILES = 10000


def valid_url(value):
    if not isinstance(value, str) or len(value) > 4096 or not value.startswith('https://'):
        return False
    try:
        uri = urlsplit(value)
        host = (uri.hostname or '').lower().rstrip('.')
        return (uri.scheme == 'https' and not uri.username and not uri.password
                and uri.port in (None, 443)
                and any(host == suffix or host.endswith('.' + suffix) for suffix in ALLOWED_CDNS))
    except ValueError:
        return False


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not valid_url(newurl):
            raise ValueError('avatar redirect leaves allowed image CDNs')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass
class _Row:
    url: str
    revision: int
    image_revision: int = 0


class AvatarProfiles:
    def __init__(self, database=DATABASE, storage=STORAGE, *, start_threads=True, fetch=None):
        self.database = Path(database)
        self.storage = Path(storage)
        self._lock = threading.RLock()
        self._rows: dict[str, _Row] = {}
        self._dirty = set()
        self._pending = set()
        self._retry_after = {}
        self._downloads = queue.Queue(maxsize=256)
        self._wake = threading.Event()
        self._ready = False
        self._start_threads = start_threads
        self._fetcher = fetch or self._fetch_remote
        self._writer = None
        self._downloader = None
        self._last_prune = 0.0

    def _db(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.database), timeout=2)
        db.execute('PRAGMA busy_timeout=2000')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('''CREATE TABLE IF NOT EXISTS avatar_current (
            uid TEXT PRIMARY KEY, url TEXT NOT NULL, revision INTEGER NOT NULL,
            image_revision INTEGER NOT NULL DEFAULT 0)''')
        return db

    def _initialize(self):
        with self._lock:
            if self._ready:
                return
            with closing(self._db()) as db:
                self._rows = {uid: _Row(url, revision, image_revision)
                              for uid,url,revision,image_revision in db.execute(
                                  'SELECT uid,url,revision,image_revision FROM avatar_current')}
            self._ready = True
            if self._start_threads:
                self._writer = threading.Thread(target=self._write_loop, name='avatar-db', daemon=True)
                self._downloader = threading.Thread(target=self._download_loop, name='avatar-image', daemon=True)
                self._writer.start()
                self._downloader.start()

    @staticmethod
    def _uid(uid):
        uid = str(uid or '').strip()
        return uid if 1 <= len(uid) <= 80 and uid.isascii() and uid.isdigit() else ''

    def observe(self, uid, avatar_url):
        uid = self._uid(uid)
        if not uid or not valid_url(avatar_url):
            return False
        self._initialize()
        with self._lock:
            old = self._rows.get(uid)
            if old and old.url == avatar_url:
                return False
            # A previously-started download can never become this revision.
            self._rows[uid] = _Row(avatar_url, (old.revision + 1 if old else 1), 0)
            self._dirty.add(uid)
            self._wake.set()
            return True

    def _path(self, uid):
        h = hashlib.sha256(uid.encode('ascii')).hexdigest()
        return self.storage / h[:2] / (h + '.png')

    def get(self, uid, *, schedule=True):
        uid = self._uid(uid)
        if not uid:
            return {'ready': False, 'version': 0}
        self._initialize()
        with self._lock:
            row = self._rows.get(uid)
            if row is None:
                return {'ready': False, 'version': 0}
            path = self._path(uid)
            ready = row.image_revision == row.revision and path.is_file()
            if not ready and schedule:
                self._schedule(uid, row)
            return {'ready': ready, 'version': row.revision if ready else 0,
                    'image': f'/api/avatar/image?uid={uid}&v={row.revision}' if ready else '',
                    'path': str(path) if ready else ''}

    def batch(self, uids):
        # At most the current visible UI page; never queue all 70k historical UIDs.
        uids = list(dict.fromkeys(str(x) for x in uids))[:120]
        return {u: self.get(u) for u in uids if self._uid(u)}

    def image_bytes(self, uid):
        item = self.get(uid)
        if item['ready']:
            try:
                return Path(item['path']).read_bytes()
            except OSError:
                return None
        return None

    def _schedule(self, uid, row):
        if uid in self._pending or time.monotonic() < self._retry_after.get(uid, 0):
            return
        try:
            self._downloads.put_nowait((uid, row.url, row.revision))
            self._pending.add(uid)
        except queue.Full:
            pass

    @staticmethod
    def _fetch_remote(url):
        request = Request(url, headers={'User-Agent': 'TikTokLIVECollector/3.22 avatar-cache',
                                        'Accept': 'image/png,image/jpeg,image/webp'})
        with build_opener(_SafeRedirect()).open(request, timeout=5) as response:
            if not valid_url(response.geturl()):
                raise ValueError('unexpected image host')
            media = (response.headers.get('Content-Type') or '').lower().split(';')[0].strip()
            if media not in ('image/jpeg', 'image/png', 'image/webp'):
                raise ValueError('not an expected avatar image')
            if int(response.headers.get('Content-Length') or 0) > MAX_REMOTE_BYTES:
                raise ValueError('avatar exceeds download limit')
            raw = response.read(MAX_REMOTE_BYTES + 1)
            if len(raw) > MAX_REMOTE_BYTES:
                raise ValueError('avatar exceeds download limit')
            return raw

    @staticmethod
    def _png_bytes(raw):
        from PIL import Image, ImageOps, UnidentifiedImageError
        with Image.open(BytesIO(raw)) as img:
            if img.width > 4096 or img.height > 4096 or img.width < 1 or img.height < 1:
                raise ValueError('invalid avatar dimensions')
            img = ImageOps.exif_transpose(img).convert('RGBA')
            img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)
            out = BytesIO()
            img.save(out, format='PNG', optimize=True)
            if out.tell() > 500_000:
                raise ValueError('decoded avatar too large')
            return out.getvalue()

    def _download_loop(self):
        while True:
            uid,url,revision = self._downloads.get()
            started = time.monotonic()
            try:
                raw = self._fetcher(url)
                png = self._png_bytes(raw)
                with self._lock:
                    row = self._rows.get(uid)
                    if row is None or row.revision != revision or row.url != url:
                        continue
                    dest = self._path(uid)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dest.with_suffix('.tmp')
                    try:
                        tmp.write_bytes(png)
                        os.replace(tmp, dest)
                    finally:
                        try: tmp.unlink(missing_ok=True)
                        except OSError: pass
                    row.image_revision = revision
                    self._dirty.add(uid)
                    self._wake.set()
                self._prune_cache()
            except Exception:
                with self._lock:
                    self._retry_after[uid] = time.monotonic() + 90
            finally:
                with self._lock:
                    self._pending.discard(uid)
                self._downloads.task_done()
                # Deliberately low-frequency; image I/O must not contend with a LIVE.
                wait = 0.7 - (time.monotonic() - started)
                if wait > 0:
                    time.sleep(wait)

    def _write_loop(self):
        while True:
            self._wake.wait(0.7)
            self._wake.clear()
            try:
                self.flush()
            except (OSError, sqlite3.Error):
                self._wake.set()
                time.sleep(1)

    def flush(self):
        self._initialize()
        with self._lock:
            ids = list(self._dirty)[:1000]
            rows = [(uid, self._rows[uid].url, self._rows[uid].revision,
                     self._rows[uid].image_revision) for uid in ids]
        if not rows:
            return 0
        with closing(self._db()) as db, db:
            db.executemany('''INSERT INTO avatar_current(uid,url,revision,image_revision)
                VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
                url=excluded.url,revision=excluded.revision,
                image_revision=excluded.image_revision''', rows)
        with self._lock:
            # Never discard a newer pending observation published during commit.
            for uid,url,rev,img_rev in rows:
                current = self._rows.get(uid)
                if current and (current.url,current.revision,current.image_revision) == (url,rev,img_rev):
                    self._dirty.discard(uid)
            if self._dirty:
                self._wake.set()
        return len(rows)

    def _prune_cache(self):
        now = time.monotonic()
        if now - self._last_prune < 240:
            return
        self._last_prune = now
        try:
            files = [p for p in self.storage.glob('*/*.png') if p.is_file()]
            total = sum(p.stat().st_size for p in files)
            if len(files) <= MAX_CACHE_FILES and total <= MAX_CACHE_BYTES:
                return
            files.sort(key=lambda p: p.stat().st_mtime)
            count = len(files)
            for p in files:
                if count <= MAX_CACHE_FILES*0.9 and total <= MAX_CACHE_BYTES*0.9:
                    break
                size = p.stat().st_size
                p.unlink(missing_ok=True)
                total -= size;count -= 1
        except OSError:
            pass


PROFILES = AvatarProfiles()
