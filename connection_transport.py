"""Instance-local transport adapter for pinned TikTokLive 6.6.6.

No global monkey patches, account cookies, alternate signing providers or packet
callbacks. The upstream protocol decoder and Collector event handlers stay intact.
"""
import asyncio
import json
import os
import traceback
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

import auth_session


_AUTH_COOKIE_NAMES = ("tt-target-idc", "sessionid", "sessionid_ss", "sid_tt")

def _install_authenticated_session(web, session_id, tt_target_idc):
    """Install exactly one copy of each auth cookie.

    TikTokLive 6.6.6 seeds a domainless ``tt-target-idc=useast1a`` cookie.
    ``set_session`` adds the authenticated IDC on ``.tiktok.com`` instead of
    replacing that seed.  httpx then raises CookieConflict when TikTokLive asks
    for ``cookies.get('tt-target-idc')`` while fetching the signed WebSocket.

    Delete every auth-cookie variant across all domains first, then let the
    upstream ``set_session`` method recreate the canonical .tiktok.com cookies.
    This uses only public httpx/TikTokLive cookie APIs and never logs secrets.
    """
    # Delete by concrete (domain, path, name) from the underlying CookieJar.
    # This avoids any name-only lookup/delete ambiguity when httpx already has
    # both TikTokLive's domainless seed and an authenticated .tiktok.com cookie.
    jar = getattr(web.cookies, "jar", None)
    if jar is None:
        raise RuntimeError("TikTok cookie jar is unavailable")
    for cookie in list(jar):
        if cookie.name in _AUTH_COOKIE_NAMES:
            try:
                jar.clear(cookie.domain, cookie.path, cookie.name)
            except KeyError:
                pass
    web.set_session(str(session_id or ""), str(tt_target_idc or ""))

    # Fail locally with a non-secret diagnostic instead of entering the network
    # reconnect loop if a future upstream version reintroduces duplicate names.
    try:
        installed_idc = web.cookies.get("tt-target-idc")
        installed_sid = web.cookies.get("sessionid")
    except Exception as exc:
        if type(exc).__name__ == "CookieConflict":
            raise RuntimeError("Authenticated TikTok cookie namespace is ambiguous after normalization") from exc
        raise
    if installed_idc != str(tt_target_idc or "") or installed_sid != str(session_id or ""):
        raise RuntimeError("Authenticated TikTok cookies could not be installed consistently")


def server_uri(response, defaults):
    """Keep the server's query byte-for-byte; never overwrite its route values.

    Route values can already contain percent escapes (signed tokens). Preserve
    those escapes while encoding literal query delimiters. No duplicate fallback
    version_code is appended to a server-directed connection.
    """
    parts = urlsplit(response.push_server)
    if parts.scheme != 'wss' or not parts.hostname or parts.username or parts.password:
        raise ValueError('Invalid secure WebSocket endpoint from signing service')
    if parts.fragment:
        raise ValueError('Unexpected fragment in WebSocket endpoint')
    query = parts.query
    seen = {k for k, _ in parse_qsl(query, keep_blank_values=True)}
    additions = []
    for source in (response.route_params, defaults):
        for key, value in source.items():
            if key in seen or value is None or value == '':
                continue
            seen.add(key)
            additions.append(quote(str(key), safe='') + '=' + quote(str(value), safe='%'))
    if additions:
        query += ('&' if query and not query.endswith('&') else '') + '&'.join(additions)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ''))


def status_code(exc):
    for obj in (exc, getattr(exc, 'response', None)):
        value = getattr(obj, 'status_code', None)
        if value is not None:
            try:
                return int(value)
            except (ValueError, TypeError):
                pass
    return None


@dataclass
class RetryPolicy:
    profile: str = 'server'
    failures: int = 0

    def success(self):
        self.failures = 0

    def failure(self, code):
        self.failures += 1
        # Only a bad-request handshake calls for a different URI construction.
        # Authentication/rate-limit errors never trigger identity/provider changes.
        if code == 400:
            self.profile = 'upstream' if self.profile == 'server' else 'server'
        return (3, 6, 15, 30, 60, 120)[min(self.failures - 1, 5)]


def safe_error(exc):
    # Never put request URLs, signed query values or cookies in the diagnostic.
    # Stack frames have filenames/function/line only, without locals/source lines.
    frames = traceback.extract_tb(exc.__traceback__)
    return {
        'error_class': type(exc).__name__,
        'http_status': status_code(exc),
        'stack': [{'file': f.filename.replace('\\', '/').rsplit('/', 1)[-1],
                   'line': f.lineno, 'function': f.name} for f in frames],
    }


class ConnectionTransport:
    def __init__(self, log):
        self.log = log
        self.policy = RetryPolicy()
        self.stage = 'idle'
        self.host = None
        self.client = None
        self._stream = None
        self._stop = None
        self._start = None
        self.last_failure = None
        self.auth_mode = 'anonymous'
        self.auth_source = 'none'
        self.auth_target_idc = None
        # v2.24.2: zombie-stream watchdog. A busy LIVE should never go minutes
        # without a decoded message; if it does, force the existing reconnect path.
        self.stream_idle_timeout = 180.0

    def snapshot(self):
        return {'profile': self.policy.profile, 'stage': self.stage,
                'host': self.host, 'last_failure': self.last_failure,
                'auth_mode': self.auth_mode, 'auth_source': self.auth_source,
                'auth_target_idc': self.auth_target_idc}

    def create_client(self, target):
        from TikTokLive import TikTokLiveClient
        from TikTokLive.client.ws.ws_utils import build_webcast_uri
        from TikTokLive.client.ws.ws_connect import WebcastConnect
        # Transport uses one coherent upstream device/locale preset. UI Japanese
        # names still come from the existing local gift-name resolver.
        client = TikTokLiveClient(unique_id=target, ws_kwargs={
            'open_timeout': 20, 'close_timeout': 3,
        })
        # v2.26.3: optional authenticated WebSocket mode.  Anonymous remains the
        # default.  Credentials are loaded locally and never written to logs or
        # Collector session exports.  TikTokLive requires the signing host to be
        # explicitly whitelisted before it will forward an authenticated session.
        auth = auth_session.load_credentials()
        if auth:
            from TikTokLive.client.web.web_settings import WebDefaults
            sign_host = WebDefaults.tiktok_sign_url.split('://', 1)[-1].split('/', 1)[0]
            if sign_host != auth_session.SIGN_HOST:
                raise RuntimeError(f'Unexpected TikTok signing host: {sign_host}')
            os.environ['WHITELIST_AUTHENTICATED_SESSION_ID_HOST'] = sign_host
            _install_authenticated_session(client.web, auth['session_id'], auth['tt_target_idc'])
            self.auth_mode = 'authenticated'
            self.auth_source = str(auth.get('source') or 'local')
            self.auth_target_idc = str(auth.get('tt_target_idc') or '')
            self.log('AUTH ' + json.dumps({
                'mode': self.auth_mode,
                'source': self.auth_source,
                'target_idc': self.auth_target_idc,
                'sign_host': sign_host,
                'secret_logged': False,
            }, ensure_ascii=False))
        else:
            self.auth_mode = 'anonymous'
            self.auth_source = 'none'
            self.auth_target_idc = None
            # Do not inherit an authorization intended for another run.
            os.environ.pop('WHITELIST_AUTHENTICATED_SESSION_ID_HOST', None)
        self.client = client
        self.stage, self.host = 'room_lookup', None
        owner = self
        profile = self.policy.profile

        class ObservedConnect(WebcastConnect):
            def __init__(self, **kwargs):
                response = kwargs['initial_webcast_response']
                if profile == 'server':
                    uri = server_uri(response, kwargs['base_uri_params'])
                else:
                    uri = build_webcast_uri(response, kwargs['base_uri_params'], kwargs['base_uri_append_str'])
                owner.stage, owner.host = 'websocket_handshake', urlsplit(uri).hostname
                owner.log('TRANSPORT ' + json.dumps({'stage': owner.stage,
                    'profile': profile, 'host': owner.host}, ensure_ascii=False))
                kwargs['uri'] = uri
                super().__init__(**kwargs)

            async def __aiter__(self):
                """Break zombie WebSocket sessions that stay open but stop delivering messages.

                TikTokLive 6.6.6 intentionally disables the websockets pong timeout because
                TikTok does not answer standard WebSocket pings. That also means a half-dead
                connection can otherwise remain in ``connected`` state forever. Wrap the
                upstream decoded-message iterator with a bounded idle wait so Collector's
                existing reconnect loop can recover automatically.
                """
                stream = super().__aiter__()
                while True:
                    try:
                        item = await asyncio.wait_for(
                            stream.__anext__(), timeout=owner.stream_idle_timeout
                        )
                    except StopAsyncIteration:
                        return
                    except asyncio.TimeoutError as exc:
                        owner.stage = 'stale_stream'
                        owner.log('STALE STREAM ' + json.dumps({
                            'idle_seconds': owner.stream_idle_timeout,
                            'profile': profile,
                            'host': owner.host,
                        }, ensure_ascii=False))
                        raise TimeoutError(
                            f'No TikTok event-stream message for {owner.stream_idle_timeout:.0f} seconds'
                        ) from exc
                    else:
                        owner.stage = 'receiving'
                        yield item

        client._ws._connect_generator_class = ObservedConnect
        for name, stage, optional in (
            ('fetch_room_id_from_html', 'room_html', False),
            ('fetch_room_id_from_api', 'room_api', False),
            ('fetch_is_live', 'live_check', False),
            ('fetch_gift_list', 'gift_catalog', True),
            ('fetch_signed_websocket', 'signing_service', False),
        ):
            original = getattr(client.web, name)
            async def observed(*args, _fn=original, _stage=stage, _optional=optional, **kwargs):
                owner.stage = _stage
                owner.host = urlsplit(client.web.signer._base_url).hostname if _stage == "signing_service" else None
                try:
                    if _optional:
                        return await asyncio.wait_for(_fn(*args, **kwargs), timeout=8)
                    return await _fn(*args, **kwargs)
                except Exception as exc:
                    if not _optional:
                        raise
                    owner.log('OPTIONAL CATALOG ' + json.dumps(safe_error(exc)))
                    return {}
            setattr(client.web, name, observed)
        return client

    def connected(self):
        self.stage = 'receiving'
        self.policy.success()

    def failed(self, exc):
        self.last_failure = {**safe_error(exc), 'stage': self.stage,
                             'host': self.host, 'profile': self.policy.profile}
        self.log('CONNECTION FAILURE ' + json.dumps(self.last_failure, ensure_ascii=False))
        code = status_code(exc)
        # Only alternate URI profiles when it was actually the WS handshake.
        delay = self.policy.failure(code if self.stage == 'websocket_handshake' else None)
        if code in (401, 403, 429):
            delay = max(delay, 120)
        return delay

    async def run(self, stop_event):
        """Bound startup, not stream lifetime; stop interrupts either immediately."""
        if stop_event.is_set():
            return
        self._stop = asyncio.create_task(stop_event.wait())
        shadow_mode = str(os.getenv("TLC_SHADOW_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}
        room_override = str(os.getenv("TLC_ROOM_ID_OVERRIDE") or "").strip()
        start_kwargs = {
            "fetch_room_info": False,
            "fetch_gift_info": not shadow_mode,
        }
        if shadow_mode and room_override.isdigit():
            # Primary already proved that the LIVE exists and resolved its room.  Reuse that
            # identity so the shadow does not race the production route through duplicate
            # HTML/API/live-check work. Initial/history messages are not needed for shadow
            # correlation and would only create false duplicates.
            start_kwargs.update({
                "room_id": int(room_override),
                "fetch_live_check": False,
                "process_connect_events": False,
            })
        self._start = asyncio.create_task(self.client.start(**start_kwargs))
        done, _ = await asyncio.wait((self._start, self._stop), timeout=45,
                                     return_when=asyncio.FIRST_COMPLETED)
        if self._stop in done:
            return
        if self._start not in done:
            raise TimeoutError('Connection preparation exceeded 45 seconds')
        self._stream = self._start.result()
        done, _ = await asyncio.wait((self._stream, self._stop), return_when=asyncio.FIRST_COMPLETED)
        if self._stop not in done:
            await self._stream

    async def dispose(self):
        """Dispose only this attempt. Never call upstream close/_clean_tasks:
        6.6.6 close calls run_until_complete and cancels unrelated loop tasks.
        """
        client = self.client
        owned = [self._start, self._stop, self._stream]
        if client is not None:
            owned.extend([getattr(client, '_event_loop_task', None),
                          getattr(client._ws, '_ping_loop', None)])
        tasks = {t for t in owned if t is not None and t is not asyncio.current_task()}
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if client is not None:
            # These are public HTTP close methods, avoiding global loop teardown.
            for close in (client._ws.disconnect, client.web.close,
                          client.web.signer.sdk_client.get_async_httpx_client().aclose):
                try:
                    await asyncio.wait_for(close(), timeout=5)
                except Exception as exc:
                    self.log('CLEANUP ' + type(exc).__name__)
            client.remove_all_listeners()
        self.client = self._stream = self._start = self._stop = None
