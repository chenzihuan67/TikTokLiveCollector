"""Bounded presentation journal, separate from the read-only viewer archive.

Only real cards admitted to the native frame are recorded. This is a record of
issued displays, not an acknowledgment that Windows painted every frame.
"""
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

PATH=Path(__file__).resolve().parent/'config'/'member_alert_history.sqlite3'
LIMIT=1000
_lock=threading.Lock()

def _connect():
    PATH.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(PATH,timeout=.3)
    db.execute('CREATE TABLE IF NOT EXISTS alerts (id TEXT PRIMARY KEY, first REAL NOT NULL, updated REAL NOT NULL, payload TEXT NOT NULL)')
    return db

def capture(cards):
    pending=[]
    for card in cards:
        if card.get('test'):continue
        payload={k:card.get(k) for k in ('name','tags','lines','uid','event_kind')}
        payload['target']=(card.get('viewer_key') or ('',''))[0]
        encoded=json.dumps(payload,ensure_ascii=False,sort_keys=True)
        signature=(encoded,card.get('event_stamp'))
        if card.get('_journal_signature')==signature:continue
        ident=card.setdefault('_journal_id',uuid.uuid4().hex)
        first=card.setdefault('_journal_first',time.time())
        pending.append((card,signature,(ident,first,time.time(),encoded)))
    if not pending:return
    with _lock:
        db=_connect()
        try:
            with db:
                db.executemany('INSERT INTO alerts VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET updated=excluded.updated,payload=excluded.payload',[row for _,_,row in pending])
                db.execute('DELETE FROM alerts WHERE id NOT IN (SELECT id FROM alerts ORDER BY first DESC,id DESC LIMIT ?)',(LIMIT,))
        finally:db.close()
    for card,signature,_ in pending:card['_journal_signature']=signature

def read(limit=100):
    limit=max(1,min(LIMIT,int(limit)))
    with _lock:
        if not PATH.exists():return {'items':[],'total':0,'limit':LIMIT}
        db=_connect()
        try:
            count=db.execute('SELECT count(*) FROM alerts').fetchone()[0]
            rows=db.execute('SELECT id,first,updated,payload FROM alerts ORDER BY first DESC,id DESC LIMIT ?',(limit,)).fetchall()
        finally:db.close()
    return {'items':[dict(json.loads(p),id=i,first_at=f,updated_at=u) for i,f,u,p in rows],'total':count,'limit':LIMIT}
