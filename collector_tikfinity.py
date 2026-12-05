from __future__ import annotations

import argparse, asyncio, hashlib, json, os, time, traceback
from datetime import datetime
from pathlib import Path

VERSION = "3.17.1"


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def iter_dicts(v):
    if isinstance(v, dict):
        yield v
        for x in v.values():
            yield from iter_dicts(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from iter_dicts(x)


def pick_present(d, *names):
    if not isinstance(d, dict): return None, False
    for n in names:
        if n in d: return d.get(n), True
    return None, False


def as_str(v): return "" if v in (None, "") else str(v)
def as_int(v):
    if v in (None, ""): return None
    try: return int(v)
    except Exception: return None


def normalize_treasure(event_name, data, target, room_hint=""):
    name = str(event_name or "").lower()
    root = data if isinstance(data, dict) else {}
    info = None
    for d in iter_dicts(root):
        for k in ("envelopeInfo","envelope_info","treasureBox","treasure_box","envelope"):
            if isinstance(d.get(k), dict): info = d[k]; break
        if info: break
    if info is None:
        for d in iter_dicts(root):
            if any(k in d for k in ("envelopeId","envelope_id","treasureBoxId","treasure_box_id")):
                info = d; break
    # Social Stream/TikFinity activity-feed style may expose meta.coins without envelope id.
    meta = root.get("meta") if isinstance(root.get("meta"), dict) else {}
    is_treasure = any(x in name for x in ("envelope","treasure","chest")) or bool(info)
    if not is_treasure:
        text = " ".join(str(root.get(k) or "") for k in ("type","event","eventType","label","message")).lower()
        is_treasure = any(x in text for x in ("treasure","chest","envelope"))
    if not is_treasure:
        return None
    info = info or {}
    eid = as_str(next((info.get(k) for k in ("envelopeId","envelope_id","treasureBoxId","treasure_box_id") if info.get(k) not in (None,"")), ""))
    if not eid:
        # Without an upstream id, keep source-local identity and never cross-merge money events fuzzily.
        eid = "tikfinity-local-" + hashlib.sha256(json.dumps(root, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8", "replace")).hexdigest()[:24]
    diamond_raw, diamond_present = pick_present(info, "diamondCount","diamond_count","coins","coinCount","coin_count")
    if not diamond_present and "coins" in meta:
        diamond_raw, diamond_present = meta.get("coins"), True
    people_raw, people_present = pick_present(info, "peopleCount","people_count","recipientCount","recipient_count")
    unpack_raw, unpack_present = pick_present(info, "unpackAt","unpack_at","openAt","open_at")
    room_raw, room_present = pick_present(info, "roomId","room_id")
    sender_id_raw, sender_id_present = pick_present(info, "sendUserId","send_user_id","senderUserId","sender_user_id")
    sender_name_raw, sender_name_present = pick_present(info, "sendUserName","send_user_name","senderName","sender_name")
    business_raw, business_present = pick_present(info, "businessType","business_type")
    display_raw, display_present = pick_present(root, "display","envelopeDisplay","envelope_display")
    diamond = as_int(diamond_raw) if diamond_present else None
    people = as_int(people_raw) if people_present else None
    unpack_at = as_int(unpack_raw) if unpack_present else None
    business = as_int(business_raw) if business_present else None
    display = as_int(display_raw) if display_present else None
    lifecycle = "cleanup" if display == 2 else "create" if display == 1 else "observed"
    room = as_str(room_raw) if room_present else as_str(room_hint)
    sender_id = as_str(sender_id_raw) if sender_id_present else ""
    sender_name = as_str(sender_name_raw) if sender_name_present else ""
    complete = diamond is not None and diamond > 0
    legacy_portal_total = (diamond + people) if (business == 4 and diamond is not None and diamond > 0 and people is not None and people > 0) else None
    env = {
        "envelope_id": eid, "business_type": business,
        "business_kind": "portal" if business == 4 else "user_diamond" if business == 1 else "",
        "envelope_idc": "", "diamond_count": diamond, "people_count": people,
        "total_spend_coins": diamond if complete else None, "treasure_pool_coins": diamond if complete else None, "protocol_amount_coins": diamond if complete else None, "promotion_coins": None,
        "recipient_count": people, "legacy_portal_total_coins": legacy_portal_total,
        "legacy_portal_pool_component": diamond if legacy_portal_total is not None else None, "legacy_portal_aux_component": people if legacy_portal_total is not None else None,
        "legacy_portal_aux_source": "field6_people_count" if legacy_portal_total is not None else None, "legacy_portal_total_derived": legacy_portal_total is not None,
        "legacy_portal_semantics": "v2.21-v3.10_compat" if legacy_portal_total is not None else None, "legacy_portal_confidence": "compatibility_not_protocol_money_proof" if legacy_portal_total is not None else None,
        "unpack_at": unpack_at, "create_at": "",
        "sender_user_id": sender_id, "sender_name": sender_name, "room_id": room,
        "skin_id": None, "follow_show_status": None, "display": display,
        "event_class": f"TikFinity:{event_name}", "common_method": "WebcastEnvelopeMessage",
        "lifecycle": lifecycle, "lifecycle_source": "tikfinity_local", "delivery_state": "amount_observed" if complete else "partial_observation",
        "complete": complete, "source_gap": not complete,
        "incomplete_reason": "" if complete else "TikFinity local event did not contain a positive treasure amount",
        "field_presence": {"diamond_count": bool(diamond_present), "people_count": bool(people_present), "unpack_at": bool(unpack_present), "room_id": bool(room_present), "sender_user_id": bool(sender_id_present), "sender_name": bool(sender_name_present), "business_type": bool(business_present), "display": bool(display_present)},
        "amount_source": "tikfinity-local" if complete else "", "raw_source": info,
    }
    user = {"user_id": sender_id, "nickname": sender_name, "display_id": "", "unique_id": ""} if (sender_id or sender_name) else None
    return {"schema_version":"4.0","collector_version":VERSION,"collector_session_id":"","source":"tikfinity","captured_at":now_iso(),"target":target,"room_id":room,"msg_id":"","create_time":None,"kind":"treasure_box","structured":{"type":"treasure_box","event_subtype":"envelope","user":user,"message":"Treasure","treasure_box":dict(env),"envelope":dict(env)},"raw_event_class":f"TikFinity:{event_name}","source_transport":{"library":"TikFinity Events API","mode":"local_ws","endpoint":"ws://127.0.0.1:21213/"}}


class Worker:
    def __init__(self, a):
        self.a=a; self.target=a.target if a.target.startswith("@") else "@"+a.target
        self.root=Path(a.data_root); self.root.mkdir(parents=True, exist_ok=True)
        self.stop_file=Path(a.stop_file); self.manifest=Path(a.manifest_file); self.room_id=str(a.room_id or "")
        self.state="starting"; self.connection_state="starting"; self.last_reason=""; self.error_class=""; self.last_event_at=""; self.last_hb=time.time(); self.events=0; self.envelopes=0; self.amounts=0; self.reconnects=0
        self.clean=(self.root/"events_clean.jsonl").open("a",encoding="utf-8",buffering=1)
        self.raw=(self.root/"events_tikfinity_raw.jsonl").open("a",encoding="utf-8",buffering=1)
    def write_manifest(self):
        o={"version":VERSION,"role":"optional_local_source","source":"tikfinity","library":"TikFinity Events API","pid":os.getpid(),"state":self.state,"connection_state":self.connection_state,"session_dir":str(self.root),"target":self.target,"room_id":self.room_id,"last_event_at":self.last_event_at,"last_heartbeat_at_unix":self.last_hb,"last_reason":self.last_reason,"error_class":self.error_class,"event_count":self.events,"envelope_count":self.envelopes,"amount_count":self.amounts,"reconnect_count":self.reconnects,"endpoint":"ws://127.0.0.1:21213/"}
        atomic_json_write(self.manifest, o, retries=8, raise_on_failure=False) # diagnostic status must never terminate capture
    async def run(self):
        import websockets
        self.write_manifest()
        consecutive_failures = 0
        while not self.stop_file.exists():
            try:
                self.last_hb=time.time(); self.state="running"; self.connection_state="connecting"; self.error_class=""; self.last_reason=""; self.write_manifest()
                async with websockets.connect("ws://127.0.0.1:21213/", open_timeout=2, close_timeout=1, ping_interval=20, ping_timeout=10, max_size=8*1024*1024) as ws:
                    consecutive_failures = 0
                    self.connection_state="connected"; self.write_manifest()
                    while not self.stop_file.exists():
                        self.last_hb=time.time(); self.write_manifest()
                        try:
                            msg=await asyncio.wait_for(ws.recv(),timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        ts=now_iso(); self.last_event_at=ts; self.events+=1
                        if isinstance(msg,bytes):
                            try: text=msg.decode("utf-8","replace")
                            except Exception: text=repr(msg)
                        else: text=str(msg)
                        try: obj=json.loads(text)
                        except Exception:
                            obj={"raw_text":text}
                        self.raw.write(json.dumps({"captured_at":ts,"source":"tikfinity","data":obj},ensure_ascii=False,separators=(",",":"))+"\n")
                        event_name=str(obj.get("event") or obj.get("type") or "unknown") if isinstance(obj,dict) else "unknown"
                        data=obj.get("data") if isinstance(obj,dict) and isinstance(obj.get("data"),(dict,list)) else obj
                        rec=normalize_treasure(event_name,data,self.target,self.room_id)
                        if rec:
                            rec["collector_session_id"]=self.root.name
                            env=((rec.get("structured") or {}).get("envelope") or {})
                            if env.get("room_id"): self.room_id=str(env.get("room_id")); rec["room_id"]=self.room_id
                            self.envelopes+=1
                            if as_int(env.get("diamond_count")) and as_int(env.get("diamond_count"))>0: self.amounts+=1
                            self.clean.write(json.dumps(rec,ensure_ascii=False,separators=(",",":"))+"\n")
            except Exception as exc:
                self.reconnects+=1; self.state="running"; self.connection_state="reconnecting"; self.error_class=type(exc).__name__; self.last_reason=str(exc); self.write_manifest()
                # TikFinity is a local optional app. If it is absent for three attempts,
                # stop active reconnecting for this session and remain as a lightweight
                # unavailable heartbeat until the operator stops the session.
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    self.state="unavailable"; self.connection_state="unavailable"
                    if isinstance(exc, ConnectionRefusedError):
                        self.error_class = "LocalServiceNotListening"
                        self.last_reason = "No local TikFinity service accepted the connection on port 21213"
                    else:
                        self.last_reason = f"Local Events API connection failed three times ({type(exc).__name__})"
                    self.write_manifest()
                    while not self.stop_file.exists():
                        self.last_hb=time.time(); self.write_manifest(); await asyncio.sleep(5)
                    break
                # Localhost failures should resolve quickly. Long exponential retry only
                # makes the GUI look stuck when TikFinity simply is not running.
                retry_delay = 1 if consecutive_failures == 1 else 2
                deadline = time.monotonic() + retry_delay
                while not self.stop_file.exists() and time.monotonic() < deadline:
                    self.last_hb=time.time(); self.write_manifest()
                    await asyncio.sleep(min(0.25, max(0.0, deadline-time.monotonic())))
        self.state="stopped"; self.connection_state="stopped"; self.last_reason="manual_stop"; self.write_manifest()


def parse_args():
    p=argparse.ArgumentParser(); p.add_argument("--target",required=True); p.add_argument("--data-root",required=True); p.add_argument("--stop-file",required=True); p.add_argument("--manifest-file",required=True); p.add_argument("--room-id",default=""); return p.parse_args()

def main():
    a=parse_args(); w=Worker(a)
    try: asyncio.run(w.run()); return 0
    except Exception:
        w.state=w.connection_state="error"; w.error_class="FatalWorkerError"; w.last_reason=traceback.format_exc(limit=8)
        try: w.write_manifest()
        except Exception: pass
        return 2
    finally:
        try: w.clean.close(); w.raw.close()
        except Exception: pass
if __name__=="__main__": raise SystemExit(main())
