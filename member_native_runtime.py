"""Member overlay controller: native-window feed and previews without browser iframe.

Runs only when the native projection is opened.  All history reads are read-only;
no event is inserted into Collector's archive or history database by this module.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from datetime import datetime, timezone, timedelta
import os
import json

_LOOKUP_WORKERS = min(8, max(2, os.cpu_count() or 2))
import threading
import time

import mca_history
import history_database
import member_projection
import member_alert_history
import member_unicode
from member_native_overlay import _layout

_JST=timezone(timedelta(hours=9))
_lock=threading.RLock()
_lifecycle_lock=threading.RLock()
_thread=None
_stop=threading.Event()
_controller=None
_pool=None
_epoch=None
_cursor=0
_session=''
_users={}
_seen_ids={}
_history={}
_jobs={}
_retired=[]  # running timed-out work still consumes a worker slot
_generation=0
_queue=deque(maxlen=300)
_visible=[]
_previews=[]
_preview_settings=None
_positioning=False  # UI-only frame for dragging/resizing an empty native window
_viewport=(0,0)  # ephemeral actual native-window dimensions; never archived
_alert_serial=0
_serial=0
_next_add=0.0
_settings_dirty=threading.Event()
_stats={'events':0,'eligible':0,'shown':0,'lookups':0,'errors':0,'last_error':'','running':False,'feed_gaps':0}


def _local(value):
    if not value:return '未知'
    try:
        if isinstance(value,(float,int)):
            d=datetime.fromtimestamp(float(value),tz=timezone.utc)
        else:
            d=datetime.fromisoformat(str(value).replace('Z','+00:00'))
            if d.tzinfo is None:d=d.replace(tzinfo=_JST)
        return d.astimezone(_JST).strftime('%Y/%m/%d %H:%M')
    except (ValueError,TypeError,OverflowError):return '时间未知'


def _kind(v):
    k=str(v or '').lower()
    return {'envelope':'treasure_box','barrage':'join','member':'join','super_fan_join':'join'}.get(k,k)


def _num(v):
    if v is None or isinstance(v,bool):return None
    try:return int(v)
    except (ValueError,TypeError,OverflowError):return None


def _qualify(level,fan,cfg):
    a=level is not None and level>=_num(cfg.get('min_user_level')) if _num(cfg.get('min_user_level')) is not None else False
    if not cfg.get('enable_fan_level'):return a
    b=fan is not None and fan>=_num(cfg.get('min_fan_level')) if _num(cfg.get('min_fan_level')) is not None else False
    return a and b if cfg.get('level_logic')=='and' else a or b


def _category(history,cfg):
    history=history_database.visit_window(history,cfg.get('frequent_window_days',30))
    if history.get('error') or history.get('not_initialized'):return 'unavailable',False
    if not history.get('found'):return 'unrecorded',False
    frequent=(_num(history.get('recent_sessions')) or 0)>=(_num(cfg.get('frequent_min_sessions')) or 4)
    days=history.get('days_since')
    if days is not None and float(days)>=float(cfg.get('long_absence_days',14)):return 'long_absence',frequent
    if frequent:return 'frequent',False
    return 'returning',False


def _enabled_category(category,cfg):
    return category=='unavailable' or bool(cfg.get({'unrecorded':'category_unrecorded','long_absence':'category_long_absence','frequent':'category_frequent','returning':'category_returning'}.get(category,''),False))


def _duration(level,cfg,quick=False):
    base=max(2,min(120,_num(cfg.get('duration_seconds')) or 12))
    for rule in sorted(cfg.get('duration_rules') or [],key=lambda r:-(_num(r.get('level')) or 0)):
        floor=_num(rule.get('level'))
        if floor is not None and level is not None and level>=floor:
            base=max(2,min(120,_num(rule.get('seconds')) or base));break
    return max(3,min(6,round(base/5))) if quick else base


_ACTIONS={'zh':{'comment':'刚刚评论','gift':'刚刚送礼','like':'刚刚点赞','follow':'刚刚关注','share':'刚刚分享','treasure_box':'刚刚参与宝箱','emote_chat':'刚刚发表情评论','join':'再次进入直播间'},
            'ja':{'comment':'コメントしました','gift':'ギフトを送りました','like':'いいねしました','follow':'フォローしました','share':'シェアしました','treasure_box':'宝箱','emote_chat':'絵文字を送りました','join':'再入室しました'},
            'en':{'comment':'Just commented','gift':'Just sent a gift','like':'Just liked','follow':'Just followed','share':'Just shared','treasure_box':'Treasure activity','emote_chat':'Just sent an emote','join':'Entered again'}}

def _line_set(category,level,fan,history,cfg,entry,event_kind,join_count,frequent_also=False,history_level=False):
    history=history_database.visit_window(history,cfg.get('frequent_window_days',30))
    lang=cfg.get('language','ja')
    labels={
      'zh':{'unrecorded':'以前没有查到他的记录（不代表第一次来）','long_absence':'好久没来了！','frequent':'经常来的老观众','returning':'老观众又来了','unavailable':'历史暂时无法查询',
        'level':'用户等级','fan':'粉丝等级','historical':'上次记录的等级','join':'这场直播第 {n} 次进来','other':'有新互动：{kind}','last':'上次记录到他：{date}','freq':'以前来过 {n} 场直播，最近 {days} 天来了 {recent} 场。','stats':'上次那场：评论 {c} 条，礼物 {g} 次，宝箱相关 {b} 条。','uncertain':'历史记录可能不完整。','comment':'上次说：'},
      'ja':{'unrecorded':'以前の参加は未確認','long_absence':'以前にも参加','frequent':'常連さん','returning':'また来てくれました','unavailable':'過去の記録を確認できません',
        'level':'視聴者レベル','fan':'ファンレベル','historical':'前回記録したレベル','join':'今回の配信で {n} 回目の入室','other':'新しい反応：{kind}','last':'前回確認：{date}','freq':'これまで {n} 回の配信に来ています。直近 {days} 日では {recent} 回です。','stats':'前回：コメント {c} 件、ギフト {g} 回、宝箱関連 {b} 件。','uncertain':'過去の記録には抜けがある可能性があります。','comment':'前回のコメント：'},
      'en':{'unrecorded':'No earlier record found (not necessarily a first visit)','long_absence':'Back after a long break!','frequent':'Frequent returning viewer','returning':'Welcome back','unavailable':'Previous history unavailable',
        'level':'Viewer level','fan':'Fan level','historical':'Previously recorded level','join':'Entry #{n} this stream','other':'New activity: {kind}','last':'Last seen: {date}','freq':'Seen in {n} previous streams; {recent} in the past {days} days.','stats':'Last stream: {c} comments, {g} gifts, {b} treasure records.','uncertain':'The recorded history may be incomplete.','comment':'Last comment: '}}
    if lang not in labels:lang='ja'
    if (cfg.get('show_mca_activity') or cfg.get('show_mca_object')) and category in ('unrecorded','unavailable') and mca_history.prior_day(history,entry):category='returning'
    w=labels[lang]
    tags=[];lines=[]
    if cfg.get('show_user_level') and level is not None:tags.append(f"{w['historical'] if history_level else w['level']} {level}")
    if cfg.get('show_fan_level') and fan is not None:tags.append(f"{w['fan']} {fan}")
    if cfg.get('concise_alerts'):
        if cfg.get('show_category'):
            compact={
                'ja':{'unrecorded':'過去の記録なし','unavailable':'履歴を確認できません','frequent':'常連さん','returning':'再訪','long_absence':'久しぶりの再訪'},
                'zh':{'unrecorded':'未查到以往记录','unavailable':'历史暂不可用','frequent':'常客','returning':'回访','long_absence':'久未回访'},
                'en':{'unrecorded':'No earlier record','unavailable':'History unavailable','frequent':'Regular viewer','returning':'Returning viewer','long_absence':'Returning viewer'}}
            summary=compact[lang][category]
            days=_num(history.get('days_since'))
            if days is not None and category not in ('unrecorded','unavailable'):
                recency={'ja':f'前回の記録は{days}日前','zh':f'上次记录在{days}天前','en':f'Last seen {days}d ago'}[lang] if days else {'ja':'24時間以内に記録あり','zh':'24小时内有记录','en':'Seen within 24h'}[lang]
                summary=(compact[lang]['frequent']+' · ' if category=='frequent' or frequent_also else '')+recency
            if cfg.get('show_first_event') and event_kind=='join' and join_count==1:
                summary={'ja':'入室','zh':'入场','en':'Joined'}[lang]+' · '+summary
            if category in ('unrecorded','unavailable') and not cfg.get('show_unknown_history'):
                summary={'ja':'参加しました','zh':'入场','en':'Joined'}[lang] if cfg.get('show_first_event') and event_kind=='join' and join_count==1 else ''
            if summary:tags.append(summary)
        if cfg.get('show_first_event'):
            if event_kind!='join':
                lines.append(_ACTIONS[lang].get(event_kind,event_kind))
            elif join_count>1:
                lines.append({'ja':f'この配信で{join_count}回目の入室','zh':f'本场第{join_count}次入场','en':f'Entry #{join_count} this stream'}[lang])
            elif not cfg.get('show_category'):
                lines.append({'ja':'入室','zh':'入场','en':'Joined'}[lang])
    else:
        if cfg.get('show_category'):
            recency=''
            days=history.get('days_since')
            if days is not None and category not in ('unrecorded','unavailable'):
                days=max(0,int(float(days)))
                recency=({'zh':f'{days}天前有记录','ja':f'{days}日前に記録','en':f'Seen {days}d ago'}).get(lang,'') if days else {'zh':'24小时内有记录','ja':'24時間以内に記録','en':'Seen within 24h'}.get(lang,'')
            if category not in ('unrecorded','unavailable') or cfg.get('show_unknown_history'):tags.append(w[category]+(' · '+recency if recency else ''))
            if frequent_also and category=='long_absence':tags.append(w['frequent'])
        if cfg.get('show_first_event'):
            action=w['join'].format(n=join_count) if event_kind=='join' else _ACTIONS[lang].get(event_kind,w['other'].format(kind=event_kind))
            lines.append(action+' · '+_local(entry.get('time')))
    days=history.get('recent_window_days')
    total=history.get('past_sessions')
    recent=history.get('recent_sessions')
    if cfg.get('show_frequency') and history.get('found') and total is not None:
        show_total=cfg.get('show_total_frequency',True)
        show_recent=cfg.get('show_recent_frequency',True) and recent is not None and days is not None
        if show_recent and not show_total:
            lines.append({'ja':f'直近{days}日で{recent}配信','zh':f'近{days}天有{recent}场记录','en':f'{recent} streams in {days} days'}[lang])
        elif show_recent and show_total:
            if cfg.get('concise_alerts'):
                lines.append({'zh':f'近{days}天有{recent}场记录，累计{total}场。','ja':f'直近{days}日で{recent}配信（通算{total}配信）','en':f'Seen in {recent} streams in {days} days; {total} overall.'}[lang])
            else:
                lines.append(w['freq'].format(n=total,recent=recent,days=days))
        elif show_total:
            lines.append({'zh':f'累计有{total}场记录。','ja':f'これまでに{total}配信で記録。','en':f'Seen in {total} recorded streams.'}[lang])
    if cfg.get('show_interaction_sessions') and days and recent:
        counts=[(history.get('recent_comment_sessions'),{'zh':'有评论','ja':'でコメント','en':' with comments'}[lang]),
                (history.get('recent_gift_sessions'),{'zh':'有送礼','ja':'でギフト','en':' with gifts'}[lang])]
        unit={'zh':'场','ja':'配信','en':' streams'}[lang]
        fragments=[f'{count}{unit}{label}' for count,label in counts if count]
        if fragments:
            prefix={'zh':f'近{days}天：','ja':f'直近{days}日：','en':f'Last {days} days: '}[lang]
            if cfg.get('show_frequency') and cfg.get('concise_alerts') and history.get('found') and cfg.get('show_recent_frequency',True) and total is not None:
                prefix=''
            lines.append(prefix+(', ' if lang=='en' else '、').join(fragments))
    if cfg.get('show_last_comment') and history.get('latest_comment'):
        stamp=_local(history['latest_comment_at'])[:10] if history.get('latest_comment_at') else ''
        label={'zh':'最近留言','ja':'直近のコメント','en':'Latest comment'}[lang]
        lines.append(f"{label}{' ('+stamp+')' if stamp else ''}：「{str(history['latest_comment'])[:160]}」")
    if cfg.get('show_first_observed') and history.get('first_observed'):
        first=_local(history['first_observed'])[:10]
        lines.append({'zh':f'最早在{first}留下记录。','ja':f'最も古い記録は{first}です。','en':f'Earliest record: {first}.'}[lang])
    last=history.get('last_visit') or {}
    if cfg.get('show_previous_time'):
        if last.get('last_seen'):lines.append(w['last'].format(date=_local(last['last_seen'])))
        elif category=='unrecorded' and cfg.get('show_unknown_history'):lines.append(w['unrecorded'])
        elif category=='unavailable' and cfg.get('show_unknown_history'):lines.append(w['unavailable'])
    if cfg.get('show_previous_stats') and last:
        cv=[last.get('comments'),last.get('gifts'),last.get('treasure_observations')]
        if any(x is not None for x in cv):lines.append(w['stats'].format(c=cv[0] if cv[0] is not None else '？',g=cv[1] if cv[1] is not None else '？',b=cv[2] if cv[2] is not None else '？'))
    if cfg.get('show_unknown_history') and history.get('found') and history.get('coverage')!='verified':lines.append(w['uncertain'])
    old_day=mca_history.prior_day(history,entry) if cfg.get('show_mca_activity') else None
    if old_day:
        lines.append({'ja':f'{old_day.replace("-","/")} にギフト','zh':f'{old_day} 送过礼物','en':f'Gift on {old_day}'}[lang])
    allocation=(history.get('mca') or {}).get('allocation')
    if cfg.get('show_mca_object') and allocation:
        fact={'mca':{'first_day':allocation['day'],'first_end':allocation['end']}}
        if mca_history.prior_day(fact,entry):
            when=allocation['day'].replace('-','/')
            label={'ja':f"{when} {allocation['mode']} · {allocation['object']}にギフト",
                   'zh':f"{when} {allocation['mode']} · 送礼归属 {allocation['object']}",
                   'en':f"{when} {allocation['mode']} · gifts for {allocation['object']}"}
            lines.append(label[lang])
    return tags[:4],lines[:10]


def _enqueue_alert(entry,h,cfg,level,fan,history_level=False,quick=False,force=False):
    global _alert_serial
    cat,frequent=_category(h,cfg)
    if (cfg.get('show_mca_activity') or cfg.get('show_mca_object')) and cat in ('unavailable','unrecorded') and mca_history.prior_day(h,entry):cat='returning'
    if not force and cat=='unavailable' and cfg.get('history_failure_mode')!='show_unavailable':return False
    if not force and not _enabled_category(cat,cfg):return False
    _alert_serial+=1
    tags,lines=_line_set(cat,level,fan,h,cfg,entry,_kind(entry.get('kind')),entry.get('join_count',1),frequent,history_level)
    source={'entry':dict(entry),'origin_entry':dict(entry),'history':dict(h),'level':level,'fan':fan,'historical':history_level}
    entry_id=f"native-{_alert_serial}"
    uid=str(entry.get('uid') or '').strip()
    key=(('__test__' if entry.get('test') else str(entry.get('target') or '')),uid) if uid else None
    # The same viewer owns ONE active alert. Re-entry and subsequent events
    # update/extend that alert; event history is never duplicated by display.
    if key is not None:
        for old in list(_visible)+list(_queue):
            if old.get('viewer_key')==key:
                old.update(name=member_unicode.truncate(entry.get('nickname') or old.get('name') or '視聴者',100),tags=tags,lines=lines,
                           avatar_url=entry.get('avatar_url') or old.get('avatar_url') or '',
                           duration=_duration(level,cfg,quick=quick),event_kind=_kind(entry.get('kind')))
                if old.get('expires') is not None:
                    old['expires']=time.monotonic()+old['duration']
                    old['activity_deadline']=time.monotonic()+2*old['duration']
                # Re-entry or another *enabled* event may update an active card,
                # but keep its original creation event for audit/re-render.
                source['origin_entry']=dict((old.get('source') or {}).get('origin_entry') or
                                            (old.get('source') or {}).get('entry') or entry)
                old['source']=source;old['event_stamp']=time.time_ns()
                old['base_lines']=list(lines)
                old['updated_at']=time.monotonic()
                return True
    card={'id':entry_id,'uid':uid,'avatar_url':entry.get('avatar_url') or '',
          'name':member_unicode.truncate(entry.get('nickname') or {'ja':'視聴者','en':'Viewer','zh':'观众'}.get(cfg.get('language'),'Viewer'),100), 'tags':tags,'lines':lines,'test':bool(entry.get('test')),
          'updated_at':time.monotonic(),'viewer_key':key,'expires':None,'duration':_duration(level,cfg,quick=quick),'quick':quick,'event_kind':_kind(entry.get('kind'))}
    card['source']=source;card['event_stamp']=time.time_ns()
    if len(_queue)==_queue.maxlen: _stats['errors']+=1;_stats['last_error']='提醒排队已满，最旧的未显示提醒被丢弃'
    _queue.append(card);_stats['eligible']+=1
    return True


def _background_history(uid,target,room,session,days,handle=''):
    profile=history_database.member_visit_profile(uid,target or None,room or None,session or None,days,query_budget_seconds=5)
    return mca_history.attach_prior(profile,uid,target,handle)


def _join_ok(u,event,cfg):
    now=time.monotonic();room=str(event.get('room_id') or ''),str(event.get('msg_id') or '')
    key='|'.join(room)
    recent=u.setdefault('join_ids',{})
    if room[1] and key in recent:return False
    previous=u.get('join_at',0)
    last_kind=u.get('join_kind')
    event_kind=str(event.get('kind') or 'join')
    special=event_kind in ('member','barrage','super_fan_join')
    last_special=last_kind in ('member','barrage','super_fan_join')
    if previous and now-previous<float(cfg.get('duplicate_join_seconds',2)) and ((not room[1] or not u.get('join_msg_id')) or special!=last_special):return False
    if room[1]:
        recent[key]=now
        if len(recent)>120:recent.pop(next(iter(recent)))
    u['join_at']=now;u['join_msg_id']=room[1];u['join_kind']=event_kind;u['join_count']=u.get('join_count',0)+1
    return True



def _refresh_existing(uid, e, u, cfg):
    """Refresh a displayed viewer without converting a disabled event into a trigger.

    Trigger checkboxes govern the action *shown* on existing cards as well as
    creation of new cards. Disabled interactions may update known user metadata
    and (when configured) extend a card's deadline, but they must not replace
    its entrance/trigger message or bring the card to the top of the stack.
    """
    key=(str(e.get('target') or u.get('target') or ''), uid)
    kind=_kind(e.get('kind'))
    action_enabled=kind in cfg.get('trigger_kinds',['join'])
    found=False
    now=time.monotonic()
    for card in list(_visible)+list(_queue):
        if card.get('viewer_key')!=key:continue
        if e.get('avatar_url'):
            card['avatar_url']=e['avatar_url']
        if e.get('nickname'):
            card['name']=member_unicode.truncate(e['nickname'],100)
        history=u.get('last_history')
        model=card.get('source') or {}
        # Keep the actual card's last *enabled* trigger for rebuilds, including
        # when an older activity arrives after a queued join history lookup.
        display_entry=dict(e,join_count=u.get('join_count',1)) if action_enabled else dict(model.get('entry') or {})
        display_kind=_kind(display_entry.get('kind')) if display_entry else card.get('event_kind','join')
        if history:
            cat,frequent=_category(history,cfg)
            level=u.get('level')
            if level is None and cfg.get('use_historical_level'):level=_num(history.get('recent_user_level'))
            tags,base=_line_set(cat,level,u.get('fan'),history,cfg,display_entry,
                                display_kind,display_entry.get('join_count',u.get('join_count',1)),
                                frequent,u.get('level') is None)
            card['source']={'entry':display_entry,'origin_entry':dict(model.get('origin_entry') or model.get('entry') or display_entry),
                            'history':dict(history),'level':level,'fan':u.get('fan'),'historical':u.get('level') is None}
            card['tags']=tags;card['base_lines']=list(base)
        base=card.setdefault('base_lines',list(card.get('lines') or []))
        if action_enabled:
            hint=_ACTIONS.get(cfg.get('language','ja'),_ACTIONS['ja']).get(kind)
            if hint and cfg.get('show_first_event') and not cfg.get('concise_alerts'):
                if kind=='join' and u.get('join_count',0)>1:
                    n=u['join_count'];hint=({'zh':f'本场第 {n} 次进来','ja':f'今回の配信で {n} 回目の入室','en':f'Entry #{n} this stream'}).get(cfg.get('language','ja'))
                card['lines']=[hint+' · '+_local(e.get('time'))]+base[1:]
            else:card['lines']=list(base)
            card['event_kind']=kind;card['event_stamp']=time.time_ns()
        else:
            # The action is not selected: preserve the shown entrance/trigger.
            # Renders and history must agree, even after changing style/language.
            card['lines']=list(base)
        card['duration']=_duration(u.get('level') if u.get('level') is not None else _num((u.get('last_history') or {}).get('recent_user_level')),cfg)
        if card.get('expires') is not None and (cfg.get('refresh_on_activity',True) or kind=='join'):
            if kind=='join':
                card['activity_deadline']=now+2*card['duration']
                card['expires']=now+card['duration']
                card['updated_at']=now
            elif now-card.get('last_extension',0)>=2:
                # Bounded renewal: likes cannot keep a card alive forever.
                deadline=card.setdefault('activity_deadline',now+2*card['duration'])
                card['expires']=min(deadline,now+card['duration'])
                card['last_extension']=now
                if action_enabled and kind!='like':card['updated_at']=now
        found=True
    if found and action_enabled:
        u['last_shown']=now
    return found


def _member_history_key(uid,user):
    key=(uid,user.get('target',''))
    return key+(user['handle'],) if user.get('handle') else key


def _handle_event(e,cfg):
    uid=str(e.get('uid') or '').strip()
    if not uid:return
    u=_users.setdefault(uid,{'level':None,'fan':None,'join_count':0,'pending':deque(maxlen=100),'last_activity':0,'last_shown':0,'seen_alert':False})
    u['last_activity']=time.monotonic()
    for src,dest in [('user_level','level'),('fan_level','fan')]:
        if e.get(src) is not None:u[dest]=_num(e[src])
    for field in ('target','room_id','collector_session_id','nickname','avatar_url','handle'):
        if e.get(field):u[field]=e[field]
    kind=_kind(e.get('kind'))
    # Distinguish a genuinely new entry from the same platform broadcast.
    # Do not refresh/extend an alert on a duplicated entry message.
    if kind=='join' and not _join_ok(u,e,cfg):return
    # Duplicate copies of other events from authenticated/anonymous sources
    # must not endlessly refresh the timer.
    msg_id=str(e.get('msg_id') or '')
    if kind!='join' and msg_id:
        cache=u.setdefault('activity_message_ids',{})
        mid=(str(e.get('room_id') or ''),kind,msg_id)
        if mid in cache:return
        cache[mid]=time.monotonic()
        if len(cache)>250:cache.pop(next(iter(cache)))
    if _refresh_existing(uid,e,u,cfg):return
    triggers=set(cfg.get('trigger_kinds',['join']))
    should=kind in triggers
    if should and kind=='join' and not cfg.get('repeat_joins',True) and u['seen_alert']:should=False
    if should and kind!='join' and u['seen_alert']:
        should=bool(cfg.get('repeat_on_trigger')) and (time.monotonic()-u['last_shown']>=cfg.get('repeat_cooldown_seconds',60))
    if should:
        u['pending'].append(dict(e,kind=kind,join_count=u['join_count']))
    if not u['pending']:return
    live=_qualify(u['level'],u['fan'],cfg)
    historic=cfg.get('use_historical_level') and (u['level'] is None or (cfg.get('enable_fan_level') and u['fan'] is None))
    if not live and not historic:return
    cached=_history.get(_member_history_key(uid,u))
    if cached and time.monotonic()-cached[0]<(30 if cached[1].get('error') else 300):
        _resolve_user(uid,cached[1],cfg)
    # The tick scheduler batches cache misses after processing the feed.


def _schedule_history(cfg):
    _retired[:]=[f for f in _retired if not f.done()]
    if not _pool:return
    # Only two submitted/running jobs, so timeout cannot grow executor backlog.
    for uid,u in sorted(_users.items(),key=lambda item:(not bool(item[1]['pending']),-item[1]['last_activity'])):
        key=_member_history_key(uid,u)
        cached=_history.get(key)
        if cached and time.monotonic()-cached[0]< (30 if cached[1].get('error') else 300):
            if u['pending']:_resolve_user(uid,cached[1],cfg)
            continue
        if key in _jobs:continue
        if len(_jobs)+len(_retired)>=_LOOKUP_WORKERS:break
        if not u['pending'] and u.get('prefetched'):continue
        u['prefetched']=True
        future=_pool.submit(_background_history,uid,u.get('target',''),u.get('room_id',''),u.get('collector_session_id',''),cfg.get('frequent_window_days',30),u.get('handle',''))
        _jobs[key]=(future,time.monotonic(),_generation);_stats['lookups']+=1


def _resolve_user(uid,h,cfg):
    u=_users.get(uid)
    if not u:return
    if not isinstance(h,dict):h={'error':'no response'}
    live=_qualify(u['level'],u['fan'],cfg)
    use_historical=False
    level=u['level'];fan=u['fan']
    if not live and cfg.get('use_historical_level'):
        level=level if level is not None else _num(h.get('recent_user_level'))
        fan=fan if fan is not None else _num(h.get('recent_fan_level'))
        use_historical=_qualify(level,fan,cfg)
    if not live and not use_historical:
        u['pending'].clear();return
    # Keep the fetched history in this user's bounded runtime state only.
    # Future activity updates the live card without another DB lookup.
    u['last_history']=h
    while u['pending']:
        event=u['pending'].popleft()
        if _enqueue_alert(dict(event,nickname=u.get('nickname',''),avatar_url=u.get('avatar_url') or event.get('avatar_url') or ''),h,cfg,level,fan,use_historical and u['level'] is None):
            u['seen_alert']=True;u['last_shown']=time.monotonic()


def _process_jobs(cfg):
    for key,(future,started,generation) in list(_jobs.items()):
        if not future.done() and time.monotonic()-started <= max(1,min(15,_num(cfg.get('history_timeout_seconds')) or 5)):
            continue
        _jobs.pop(key,None)
        if generation!=_generation:continue
        try:
            if not future.done():
                if not future.cancel():_retired.append(future)
                raise TimeoutError('历史查询超时')
            h=future.result()
            if not isinstance(h,dict):raise ValueError('历史查询返回无效结果')
        except Exception as exc:
            h={'error':str(exc)[:250]};_stats['errors']+=1;_stats['last_error']=str(exc)[:160]
        _history[key]=(time.monotonic(),h)
        user=_users.get(key[0],{})
        if key==_member_history_key(key[0],user):_resolve_user(key[0],h,cfg)


def _make_preview(settings,scenario='frequent',nickname='',level=35,fan=20,join_count=1):
    now=datetime.now(timezone.utc)
    days={'unrecorded':0,'long_absence':max(40,_num(settings.get('long_absence_days')) or 14),'frequent':1,'returning':3,'partial':2,'historical':2,'unavailable':0}.get(scenario,2)
    window=settings.get('frequent_window_days',30)
    recent=0 if days>=window else (7 if scenario=='frequent' else 1)
    h={'found':scenario!='unrecorded','past_sessions':10,'recent_sessions':recent,'recent_window_days':settings.get('frequent_window_days',30),'days_since':days,'coverage':'unverified',
       'recent_user_level':35,'recent_fan_level':20,'last_visit':{'last_seen':(now-timedelta(days=days)).isoformat(),'comments':8,'gifts':2,'treasure_observations':1},'first_observed':(now-timedelta(days=max(80,days+10))).isoformat(),'recent_comment_sessions':min(recent,4),'recent_gift_sessions':min(recent,2),'latest_comment_at':(now-timedelta(days=days)).isoformat(),'latest_comment':'また来ます！'}
    if scenario=='unrecorded':h={'found':False,'coverage':'unverified'}
    if scenario=='partial':h['last_visit']={'last_seen':h['last_visit']['last_seen'],'comments':None,'gifts':None,'treasure_observations':None}
    if scenario=='unavailable':h={'found':False,'error':'simulated failure'}
    return {'uid':'TEST_ONLY','nickname':member_unicode.truncate(nickname or {'zh':'测试观众','ja':'テスト視聴者','en':'Test viewer'}.get(settings.get('language'),'Test viewer'),80),
      'level':level,'fan':fan,'join_count':join_count,'kind':'join','time':now.isoformat(),'test':True},h


def content_example():
    """Operator-only synthetic copy, using the exact active card formatter."""
    cfg=member_projection.get_settings()
    entry,h=_make_preview(cfg,'frequent','Sora',35,12,1)
    cat,also=_category(h,cfg)
    tags,lines=_line_set(cat,35,12,h,cfg,entry,'join',1,also)
    return {'name':entry['nickname'],'tags':tags,'lines':lines}


def preview(payload):
    """UI-only simulation; never touch Collector events, file archives or DB."""
    if not isinstance(payload,dict):raise ValueError('invalid preview payload')
    cfg={**member_projection.get_settings(),**{k:v for k,v in (payload.get('settings') or {}).items() if k in member_projection.DEFAULT}}
    scenario=str(payload.get('scenario','frequent'))
    level=_num(payload.get('level'));fan=_num(payload.get('fan'))
    entry,h=_make_preview(cfg,scenario,payload.get('nickname'),level,fan,_num(payload.get('joinCount')) or 1)
    entry['kind']=_kind(payload.get('kind','join'))
    force=payload.get('force') is True
    if not force:
        if entry['kind'] not in cfg.get('trigger_kinds',['join']):return {'ok':True,'shown':False,'reason':'trigger_disabled'}
        eff_level=level
        eff_fan=fan
        if cfg.get('use_historical_level'):
            eff_level=eff_level if eff_level is not None else h.get('recent_user_level')
            eff_fan=eff_fan if eff_fan is not None else h.get('recent_fan_level')
        if not _qualify(eff_level,eff_fan,cfg):return {'ok':True,'shown':False,'reason':'level_below_threshold'}
        cat,_=_category(h,cfg)
        if cat=='unavailable' and cfg.get('history_failure_mode')!='show_unavailable':return {'ok':True,'shown':False,'reason':'history_suppressed'}
        if not _enabled_category(cat,cfg):return {'ok':True,'shown':False,'reason':'category_disabled'}
    with _lock:
        global _previews,_preview_settings
        if payload.get('replace_test_cards') is True:
            clear_preview()
        _preview_settings=cfg
        if payload.get('mode')=='repeat_sequence':
            _previews.clear()
            for index,kind in enumerate(('join','comment','gift','like','join')):
                ee=dict(entry,kind=kind,join_count=1 if index<4 else 2)
                ee['nickname']=entry['nickname']
                _previews.append((time.monotonic()+index*.85,ee,h,cfg,True,False))
        elif payload.get('mode')=='scroll_sequence':
            _previews.clear()
            levels=[25,35,40,32,45,28]
            names={'zh':['优翔','贝贝','小满','阿龙','月见','小树'],'ja':['優翔','ベイ','さくら','リュウ','月見','こはる'],'en':['Yusho','Bey','Sakura','Ryu','Tsukimi','Koharu']}.get(cfg.get('language'),['VIP1','VIP2','VIP3','VIP4','VIP5','VIP6'])
            for idx,lvl in enumerate(levels):
                e,h2=_make_preview(cfg,('unrecorded','frequent','long_absence','returning','frequent','long_absence')[idx],names[idx],lvl,12,2 if idx==4 else 1)
                e['uid']=f'TEST_ONLY_{idx}'
                _previews.append((time.monotonic()+idx*.85,e,h2,cfg,True,False))
        else:
            _previews.clear()
            _previews.append((time.monotonic(),entry,h,cfg,False,bool(payload.get('hold'))))
        _stats['last_error']=''
    return {'ok':True,'shown':True,'reason':('repeat_sequence' if payload.get('mode')=='repeat_sequence' else 'scroll_sequence' if payload.get('mode')=='scroll_sequence' else 'forced_visual_preview' if force else 'rules_passed')}


def clear_preview():
    global _preview_settings
    with _lock:
        _preview_settings=None
        _previews.clear()
        _queue_copy=deque((c for c in _queue if not c.get('test')),maxlen=300)
        _queue.clear();_queue.extend(_queue_copy)
        _visible[:]=[c for c in _visible if not c.get('test')]
    return {'ok':True,'shown':False,'reason':'cleared'}


def set_positioning(enabled):
    """Show a temporary adjustment frame without inventing live events.

    This state is intentionally ephemeral: it is never included in archived
    observations, never enters alert queues, and defaults to hidden on start.
    """
    global _positioning
    if not isinstance(enabled, bool):
        raise ValueError('positioning must be a boolean')
    with _lock:
        if not _stats['running']:
            return {'ok': False, 'reason': 'member_window_not_running', 'positioning': False}
        _positioning=enabled
        return {'ok': True, 'positioning': _positioning}


def set_viewport(width, height):
    """Internal native-window size report; safe for drag-resizing without lost alerts."""
    global _viewport
    w=_num(width);h=_num(height)
    if w is None or h is None or not (320<=w<=4096 and 220<=h<=4096):
        raise ValueError('invalid projection viewport')
    with _lock:
        _viewport=(w,h)
    return {'ok':True}


def status():
    with _lock:return dict(_stats,queued=len(_queue),visible=len(_visible),preview_pending=len(_previews),frame_seq=_serial,positioning=_positioning,viewport=_viewport)


def _advance_cards(cfg,now):
    """One layout contract for admission AND drawing. Hidden time never counts."""
    global _next_add
    _visible[:]=[c for c in _visible if c.get('expires') is None or c['expires']>now]
    effective=_preview_settings if _preview_settings is not None and (_previews or any(c.get('test') for c in _visible)) else cfg
    layout_cfg=dict(effective,_positioning=_positioning)
    width=_viewport[0] or effective.get('window_width',780)
    height=_viewport[1] or effective.get('window_height',480)
    limit=max(1,min(7,int(effective.get('max_cards',3))))
    _visible.sort(key=lambda c:-c.get('updated_at',0))
    fitted=_layout(width,height,_visible[:limit],layout_cfg)[0]
    keep={c['id'] for c,_,_ in fitted}
    for c in list(_visible):
        if c['id'] not in keep:
            _visible.remove(c)
            c['remaining']=max(.1,c['expires']-now);c['expires']=None
            _queue.appendleft(c)
    _stats['layout_warning']=''
    if _queue and now>=_next_add:
        # Most recent arrival gets the next free slot, stable identity retained.
        c=max(_queue,key=lambda c:c.get('updated_at',0))
        candidate=sorted(_visible+[c],key=lambda c:-c.get('updated_at',0))
        fitted=_layout(width,height,candidate,layout_cfg)[0]
        if not fitted:
            _stats['layout_warning']='窗口高度不足以完整显示当前字号的卡片；提醒已排队，请增大窗口或手动调整字号。'
        if len(candidate)<=limit and len(fitted)==len(candidate):
            _queue.remove(c)
            duration=c.pop('remaining',c['duration'])
            c['expires']=now+duration+max(.12,effective.get('scroll_animation_ms',560)/1000)
            c['activity_deadline']=now+2*c['duration']
            _visible[:]=candidate
            _next_add=now+.35;_stats['shown']+=1


def settings_changed():
    _settings_dirty.set()


def _apply_presentation_settings(cfg,previous):
    """Rebuild existing card text without events, SQL queries or timer renewal."""
    global _preview_settings
    changed={k:v for k,v in cfg.items() if previous is not None and previous.get(k)!=v}
    if _preview_settings is not None:_preview_settings.update(changed)
    for _,_,_,pcfg,_,_ in _previews:pcfg.update(changed)
    for c in list(_visible)+list(_queue):
        model=c.get('source')
        if not model:continue
        effective=_preview_settings if c.get('test') and _preview_settings is not None else cfg
        h=model['history'];entry=model['entry'];cat,frequent=_category(h,effective)
        # A trigger unchecked while a card is visible cannot leave a stale
        # comment/gift/like label when the card originally came from entry.
        allowed=effective.get('trigger_kinds',['join'])
        origin=model.get('origin_entry') or entry
        if _kind(entry.get('kind')) not in allowed and _kind(origin.get('kind')) in allowed:
            entry=dict(origin);model['entry']=entry;c['event_kind']=_kind(entry.get('kind'))
        tags,lines=_line_set(cat,model['level'],model['fan'],h,effective,entry,_kind(entry.get('kind')),entry.get('join_count',1),frequent,model['historical'])
        c.update(tags=tags,lines=lines,base_lines=list(lines))
        duration=_duration(model['level'],effective,quick=c.get('quick',False))
        old=c['duration']
        if old!=float('inf') and old!=duration:
            # Keep elapsed visible time; cosmetic changes never extend lifetime.
            if c.get('expires') is not None:c['expires']+=duration-old
            if 'remaining' in c:c['remaining']=max(.1,c['remaining']+duration-old)
            c['duration']=duration


def _loop():
    global _epoch,_session,_cursor,_serial,_next_add,_generation
    last_cfg=None;last_settings_at=0;last_mca=None
    while not _stop.wait(.22):
        try:
            now=time.monotonic()
            previous=last_cfg
            forced=_settings_dirty.is_set()
            if forced or now-last_settings_at>1.0 or last_cfg is None:
                _settings_dirty.clear()
                cfg=member_projection.get_settings();last_cfg=cfg;last_settings_at=now
                revision=mca_history.revision() if cfg.get('show_mca_activity') or cfg.get('show_mca_object') else None
                if revision!=last_mca:
                    with _lock:
                        last_mca=revision
                        _generation+=1
                        for future,_,_ in _jobs.values():
                            if not future.cancel():_retired.append(future)
                        _jobs.clear();_history.clear()
                        for u in _users.values():
                            (u.get('last_history') or {}).pop('mca',None)
                        for card in list(_visible)+list(_queue):
                            ((card.get('source') or {}).get('history') or {}).pop('mca',None)
                        _apply_presentation_settings(cfg,previous)
            else:cfg=last_cfg
            controller=_controller
            if controller is None:continue
            controller.update_gui_cache()
            with controller.lock:
                if _epoch is None:
                    _epoch=controller.member_epoch;_cursor=controller.member_serial;_session=str(controller.session_dir or '')
                    new=[]
                else:
                    sess=str(controller.session_dir or '')
                    if controller.member_epoch!=_epoch or sess!=_session:
                        _epoch=controller.member_epoch;_session=sess;_cursor=0
                        with _lock:
                            _generation+=1
                            for future,_,_ in _jobs.values():
                                if not future.cancel():_retired.append(future)
                            _jobs.clear();_users.clear();_history.clear();_queue.clear();_visible.clear()
                    new=[dict(e) for e in controller.member_feed if e['seq']>_cursor]
                    if new:
                        if new[0]['seq']>_cursor+1:
                            _stats['feed_gaps']+=new[0]['seq']-_cursor-1
                            _stats['last_error']='成员提醒事件缓冲已溢出；采集归档不受影响'
                        _cursor=max(e['seq'] for e in new)
            with _lock:
                if cfg!=previous:_apply_presentation_settings(cfg,{} if forced and previous is None else previous)
                for e in new:
                    _stats['events']+=1
                    _handle_event(e,cfg)
                if len(_users)>3000:
                    active={c.get('uid') for c in list(_visible)+list(_queue)}
                    victims=sorted(((uid,u['last_activity']) for uid,u in _users.items() if uid not in active),key=lambda x:x[1])[:len(_users)-2000]
                    for uid,_ in victims:_users.pop(uid,None)
                    _stats['last_error']='成员缓存达到预算；较早且未显示的用户已释放，可再次查询'
                _process_jobs(cfg)
                _schedule_history(cfg)
                for ready,entry,h,pcfg,quick,hold in list(_previews):
                    if now<ready:continue
                    _previews.remove((ready,entry,h,pcfg,quick,hold))
                    if hold:
                        _enqueue_alert(entry,h,pcfg,entry['level'],entry['fan'],force=True)
                        for card in list(_visible)+list(_queue):
                            if card.get('viewer_key')==('__test__',entry['uid']):
                                card['duration']=float('inf')
                                if card.get('expires') is not None:card['expires']=float('inf')
                    else:_enqueue_alert(entry,h,pcfg,entry['level'],entry['fan'],quick=quick,force=True)
                _advance_cards(cfg,now)
                # Small bounded local journal; no mutation of capture/history DB.
                try:member_alert_history.capture(_visible)
                except Exception as ex:_stats["last_error"]="提醒历史保存失败："+str(ex)[:120]
                if len(_history)>350:
                    for key,_ in sorted(_history.items(),key=lambda x:x[1][0])[:len(_history)-250]:_history.pop(key,None)
                for order,card in enumerate(_visible):card['order']=order
                snapshot={'cards':[{k:v for k,v in c.items() if k in ('id','uid','name','tags','lines','test','order')} for c in _visible if not c.get('test')],
                          'preview':[{k:v for k,v in c.items() if k in ('id','uid','name','tags','lines','test','order')} for c in _visible if c.get('test')],
                          'settings':_preview_settings if (_preview_settings is not None and (_previews or any(c.get('test') for c in _visible))) else cfg,
                          'positioning':_positioning}
            current=json.dumps(snapshot,ensure_ascii=False,sort_keys=True)
            if current!=getattr(_loop,'_previous',None) or now-getattr(_loop,'_heartbeat',0)>4.0:
                member_projection.publish_native_frame(snapshot);_serial+=1;_loop._previous=current;_loop._heartbeat=now
        except Exception as ex:
            _stats['errors']+=1;_stats['last_error']=str(ex)[:200]


def _start(controller):
    global _controller,_pool,_thread,_epoch,_cursor,_session,_positioning,_viewport
    with _lock:
        if _thread is not None and _thread.is_alive():return {'ok':True,'running':True}
        _controller=controller
        _positioning=False
        _viewport=(0,0)
        _stats.update(events=0,eligible=0,shown=0,lookups=0,errors=0,last_error='',running=False,feed_gaps=0)
        _users.clear();_history.clear();_jobs.clear();_queue.clear();_visible.clear();_previews.clear()
        with controller.lock:
            _epoch=controller.member_epoch;_cursor=controller.member_serial;_session=str(controller.session_dir or '')
        _pool=ThreadPoolExecutor(max_workers=_LOOKUP_WORKERS,thread_name_prefix='member-history')
        global _next_add,_preview_settings,_generation
        _generation+=1;_next_add=0.;_preview_settings=None
        _settings_dirty.clear()
        _stop.clear();_stats['running']=True
        _loop._previous=None;_loop._heartbeat=0.0
        _thread=threading.Thread(target=_loop,name='member-native-runtime',daemon=True)
        _thread.start()
    return {'ok':True,'running':True}


def _stop_runtime():
    global _thread,_pool,_controller,_positioning,_viewport
    _stop.set()
    thread=_thread
    if thread and thread is not threading.current_thread():thread.join()
    with _lock:
        pool=_pool;_pool=None;thread=_thread;_thread=None;_controller=None
        for future,_,_ in _jobs.values():
            if not future.cancel():_retired.append(future)
        _queue.clear();_visible.clear();_previews.clear();_jobs.clear();_users.clear();_history.clear()
        global _preview_settings
        _preview_settings=None
        _positioning=False
        _viewport=(0,0)
        _stats['running']=False
    if pool:pool.shutdown(wait=False,cancel_futures=True)
    if thread and thread is not threading.current_thread():thread.join(timeout=1.0)
    member_projection.publish_native_frame({'cards':[],'preview':[],'positioning':False,'settings':member_projection.get_settings()})
    return {'ok':True}


def start(controller):
    with _lifecycle_lock:return _start(controller)


def stop():
    with _lifecycle_lock:return _stop_runtime()
