"""History routes served by the existing GUI HTTP server. No second launcher/server."""
import time
import ui_preferences
import threading
import secrets
import history_data
import history_ui

TOKEN = secrets.token_hex(24)
_store = None
_lock = threading.Lock()
_clients = {}
_hidden_clients = set()
_watching = False
LEASE_SECONDS = 20


def touch(client, hidden=None):
    global _watching
    if not client:
        return
    with _lock:
        _clients[client] = time.monotonic()
        if hidden is True:
            _hidden_clients.add(client)
        elif hidden is False:
            _hidden_clients.discard(client)
        if not _watching:
            _watching = True
            threading.Thread(target=_watch, daemon=True).start()


def release(client):
    global _store
    old = None
    with _lock:
        _clients.pop(client, None)
        _hidden_clients.discard(client)
        if not _clients:
            old, _store = _store, None
    if old is not None:
        old.close()


def _watch():
    global _watching, _store
    while True:
        time.sleep(3)
        old = None
        with _lock:
            now = time.monotonic()
            for key in list(_clients):
                if key not in _hidden_clients and now - _clients[key] > LEASE_SECONDS:
                    _clients.pop(key, None)
            if not _clients:
                old, _store = _store, None
                _watching = False
                done = True
            else:
                done = False
        if old is not None:
            old.close()
        if done:
            return



def store():
    global _store
    with _lock:
        if _store is None:
            _store = history_data.Store()
        return _store


def get(handler, path, qs, root):
    if path != '/history/all' and not path.startswith('/api/history_all/'):
        return False
    touch(handler.headers.get('X-History-Client'))
    q = {k:v[0] for k,v in qs.items()}
    try:
        if path == '/history/all':
            raw = ui_preferences.decorate(history_ui.render(TOKEN)).encode('utf-8')
            handler.send_response(200)
            handler.send_header('Content-Type','text/html; charset=utf-8')
            handler.send_header('Content-Length',str(len(raw)))
            handler.send_header('Cache-Control','no-store')
            handler.end_headers()
            handler.wfile.write(raw)
        elif path == '/api/history_all/status':
            handler.send_json(dict(store().status(), default_root=str(root)))
        elif path == '/api/history_all/query':
            handler.send_json(store().query(q))
        elif path == '/api/history_all/event':
            handler.send_json(store().detail(q.get('id'), q.get('generation')))
        elif path == '/api/history_all/export':
            chunks = store().csv_chunks(q)
            first = next(chunks)
            try:
                handler.send_response(200)
                handler.send_header('Content-Type','text/csv; charset=utf-8')
                handler.send_header('Content-Disposition','attachment; filename="history_filtered_events.csv"')
                handler.send_header('Cache-Control','no-store')
                handler.end_headers()
                handler.wfile.write(first)
                for chunk in chunks:
                    handler.wfile.write(chunk)
            finally:
                chunks.close()
        else:
            handler.send_json({'error':'not found'},404)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as e:
        handler.send_json({'error':str(e)},400)
    return True


def post(handler, path, root):
    if not path.startswith('/api/history_all/'):
        return False
    if path == '/api/history_all/release':
        try:
            body = handler.body_json()
            if body.get('token') == TOKEN:
                release(body.get('client'))
            handler.send_json({'ok':True})
        except Exception:
            handler.send_json({'ok':False},400)
        return True
    if handler.headers.get('X-History-Token') != TOKEN:
        handler.send_json({'error':'请刷新历史页面后重试。'},403)
        return True
    try:
        body = handler.body_json()
        touch(handler.headers.get('X-History-Client'))
        if path == '/api/history_all/heartbeat':
            touch(handler.headers.get('X-History-Client'), bool(body.get('hidden')))
            handler.send_json({'ok':True})
        elif path == '/api/history_all/catalog':
            sessions,warnings = history_data.catalog(root)
            targets = {}
            for s in sessions:
                targets[s['target']] = targets.get(s['target'],0)+1
            handler.send_json({'targets':targets,'warnings':warnings})
        elif path == '/api/history_all/load':
            store().start(root, body.get('target',''))
            handler.send_json({'ok':True})
        else:
            handler.send_json({'error':'not found'},404)
    except Exception as e:
        handler.send_json({'error':str(e)},400)
    return True
