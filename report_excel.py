"""Native Excel renderer, deterministic from a report_data snapshot; no AI or network.
All numeric summaries are static snapshot facts; only the sender lookup uses formulas.
"""
from collections import Counter,defaultdict
from functools import lru_cache
from datetime import datetime, timezone, timedelta, date
from statistics import mean, median
from pathlib import Path
import math, os, re, tempfile, zipfile, shutil, xml.etree.ElementTree as ET
from openpyxl import Workbook
from openpyxl.chart import LineChart, BarChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.data_source import NumData, NumVal, StrData, StrVal, AxDataSource, StrRef
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
from openpyxl.formatting.rule import DataBarRule
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.utils import get_column_letter as col
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from report_data import JST,UTC,aggregate,check_cancel,iso,valid_ja,VERSION,ReportError,report_zone,parse_time,human_time,human_range,offset_label,event_keys,incident_category,incident_code,quality_summary,participation,MAX_PAIR_CELLS
from report_i18n import TRANS,tr,sheet_names,ZH_GIFTS,QUALITY,MODE,STATUS

NAVY='183047'; TEAL='087D83'; INK='263746'; GRAY='647687'; PALE='F5F8FA'; LINE='E3EBEF'; BLUE='74A6B1'; WHITE='FFFFFF'
NUM='#,##0;[Red]-#,##0;"–"'; PCT='0.00%'; DT='yyyy/mm/dd hh:mm:ss'
MAX_ROWS=100_000; MATRIX_GIFTS=40
MAX_RENDER_CELLS=1_200_000
DEFAULT_FONT=Font(name='Calibri',size=11,color=INK)
@lru_cache(maxsize=16)
def solid(c):return PatternFill('solid',fgColor=c)
@lru_cache(maxsize=8)
def default_align(number,wrap):return Alignment(horizontal='right' if number else 'left',vertical='center',wrap_text=wrap)

def safe(v):
    if isinstance(v,str):
        s=ILLEGAL_CHARACTERS_RE.sub('\ufffd',v)
        if len(s)>32767:raise ReportError('EXCEL_TEXT_LIMIT')
        return s
    return v

def put(ws,r,c,v=None,*,font=None,fill=None,align=None,fmt=None):
    a=ws.cell(r,c);a.value=safe(v)
    if isinstance(v,str):a.data_type='s' # literal text, even = + - @
    a.font=font or DEFAULT_FONT
    if fill:a.fill=solid(fill)
    a.alignment=align or default_align(isinstance(v,(int,float)),isinstance(v,str))
    if fmt:a.number_format=fmt
    elif isinstance(v,int):a.number_format=NUM
    elif isinstance(v,datetime):a.number_format=DT
    return a

def formula(ws,r,c,f,fmt=None):
    a=put(ws,r,c,None,fmt=fmt);a.value=f;a.alignment=Alignment(vertical='center',wrap_text=True,horizontal='right' if fmt else 'left');return a

def merge(ws,r,c,last,v,font=None,fill=None,align=None):
    if last>c:ws.merge_cells(start_row=r,start_column=c,end_row=r,end_column=last)
    a=put(ws,r,c,v,font=font,fill=fill,align=align)
    if fill:
        for i in range(c,last+1):ws.cell(r,i).fill=solid(fill)
    return a

def link(cell,where):
    cell.hyperlink=Hyperlink(ref=cell.coordinate,location="'"+where.replace("'","''")+"'!A1",display=str(cell.value));cell.font=Font(name='Calibri',size=11,color=TEAL,bold=True,underline='single')

def setup(ws,title,note,ncols,home=None,t=lambda x:x):
    ws.sheet_view.showGridLines=False;ws.sheet_view.zoomScale=90
    end=min(max(ncols,4),13)
    merge(ws,1,1,end,title,Font(name='Calibri',size=19,bold=True,color=NAVY));ws.row_dimensions[1].height=32
    merge(ws,2,1,end,note,Font(name='Calibri',size=10,color=GRAY));ws.row_dimensions[2].height=33
    if home:link(put(ws,3,1,t('返回总览')),home)
    ws.sheet_properties.pageSetUpPr.fitToPage=True;ws.page_setup.orientation='landscape';ws.page_setup.fitToWidth=1;ws.page_setup.fitToHeight=0
    ws.print_title_rows='1:4';ws.sheet_view.tabSelected=False
    ws.sheet_properties.tabColor=TEAL if home is None else 'A9C3CA'

def heads(ws,row,fields):
    for j,f in enumerate(fields,1):put(ws,row,j,f,font=Font(name='Calibri',size=10,bold=True,color=WHITE),fill=NAVY,align=Alignment(wrap_text=True,vertical='center',horizontal='left'))
    ws.row_dimensions[row].height=33

def data_row(ws,r,vals,pcts=(),dates=()):
    height=19
    for j,v in enumerate(vals,1):
        fmt=PCT if j in pcts else DT if j in dates else None
        put(ws,r,j,v,fill=WHITE if r%2 else PALE,fmt=fmt)
        if isinstance(v,str) and len(v)>38:height=max(height,min(72,15*math.ceil(len(v)/35)))
    ws.row_dimensions[r].height=height

def table(ws,fields,rows,widths,name,*,pcts=(),dates=(),cancel=None,freeze='A5'):
    heads(ws,4,fields)
    for j,width in enumerate(widths,1):ws.column_dimensions[col(j)].width=width
    n=0
    for i,v in enumerate(rows,5):
        if i%1000==0:check_cancel(cancel)
        data_row(ws,i,v,pcts,dates);n+=1
    # Excel tables require at least a data row. Empty report still has header.
    if n:
        tab=Table(displayName=name,ref=f'A4:{col(len(fields))}{4+n}');tab.tableStyleInfo=TableStyleInfo(name='TableStyleLight1',showFirstColumn=False,showLastColumn=False,showRowStripes=False,showColumnStripes=False);ws.add_table(tab)
        ws.auto_filter.ref=tab.ref
    ws.freeze_panes=freeze;ws.print_area=f'A1:{col(len(fields))}{max(4,4+n)}'
    return n

def local(dt,tz=JST):return dt.astimezone(tz).replace(tzinfo=None) if dt else None

@lru_cache(maxsize=1)
def _ja_reference_seed():
    import json,sys
    base=Path(sys.executable).resolve().parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent
    try:rows=json.loads((base/'gift_ja_community_seed.json').read_text(encoding='utf-8'))['names']
    except (OSError,ValueError,KeyError):return {}
    candidates=defaultdict(set)
    for en,price,ja in rows:
        if valid_ja(ja):candidates[(en,price)].add(ja)
    return {k:next(iter(v)) for k,v in candidates.items() if len(v)==1}

def name_info(g,a,lang,names,t,allow_english=True):
    e=a['gifts'][g].latest; en=a['en'].get(g,''); ja=a['ja'].get(g,'')
    if lang=='zh' and en in ZH_GIFTS:return ZH_GIFTS[en],t('参考译名')
    if lang=='ja':
        exact=names.get('by_gift_id',{}).get(e.gid)
        provenance=names.get('source_by_gift_id',{}).get(e.gid,'')
        local_label={'override':'手动指定名称','synced-region':'地区目录名称','synced-locale':'地区目录名称','synced-community':'参考译名','learned':'实时学习名称'}.get(provenance,'本地目录')
        if valid_ja(exact) and names.get('rank_by_gift_id',{}).get(e.gid,350)>=300:return exact,t(local_label)
        if ja:return ja,t('源名称')
        if valid_ja(exact):return exact,t(local_label)
        # An English-only alias is a reference, not verified gift identity.
        fallback=names.get('by_english_name',{}).get(en) if allow_english and not e.gid else None
        if valid_ja(fallback):return fallback,t('参考译名')
        if allow_english and en and len(a['gifts'][g].prices)==1:
            price=next(iter(a['gifts'][g].prices));seed=_ja_reference_seed().get((en,price))
            if seed:return seed,t('参考译名')
    return en or ja or (e.gid if e.gid else t('未知礼物（未归并）')),t('英文回退') if lang!='en' and en else t('源名称')

def rankmap(keys,buckets):
    rank={};last=None
    for i,k in enumerate(keys,1):
        val=buckets[k].coins
        if val!=last:r=i;last=val
        rank[k]=r
    return rank

def _cache_chart(chart, labels, values):
    """Populate native chart caches so previewers do not need Excel calculation."""
    for series,nums in zip(chart.series,values):
        ref=series.val.numRef
        if ref is not None:ref.numCache=NumData(formatCode='General',ptCount=len(nums),pt=[NumVal(idx=i,v=v) for i,v in enumerate(nums) if v is not None])
        cat=series.cat
        formula=cat.numRef.f if cat and cat.numRef else cat.strRef.f if cat and cat.strRef else None
        if formula:series.cat=AxDataSource(strRef=StrRef(f=formula,strCache=StrData(ptCount=len(labels),pt=[StrVal(idx=i,v=str(v)) for i,v in enumerate(labels)])))


def _cache_lookup(path,values,cancel):
    """Write only known deterministic initial formula caches; retain formulas and calc-on-open.
    Openpyxl emits empty cached values; the cache is an OOXML standard element.
    Stream all other ZIP parts unchanged and replace the package atomically.
    """
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main';Q=lambda x:'{'+ns+'}'+x
    ET.register_namespace('',ns);ET.register_namespace('r','http://schemas.openxmlformats.org/officeDocument/2006/relationships')
    fd,tmp=tempfile.mkstemp(suffix='.xlsx',dir=Path(path).parent);os.close(fd)
    try:
        with zipfile.ZipFile(path,'r') as src,zipfile.ZipFile(tmp,'w') as dst:
            for z in src.infolist():
                check_cancel(cancel)
                if z.filename=='xl/worksheets/sheet2.xml':
                    root=ET.fromstring(src.read(z));found=set()
                    for cell in root.iter(Q('c')):
                        addr=cell.get('r')
                        if addr not in values or cell.find(Q('f')) is None:continue
                        found.add(addr);val=values[addr];v=cell.find(Q('v'))
                        if v is None:v=ET.SubElement(cell,Q('v'))
                        if val is None or isinstance(val,str):cell.set('t','str');v.text=val or ''
                        else:cell.set('t','n');v.text=str(val)
                    if found!=set(values):raise ReportError('LOOKUP_CACHE_RECONCILIATION')
                    dst.writestr(z,ET.tostring(root,encoding='utf-8',xml_declaration=True))
                else:
                    with src.open(z) as inp,dst.open(z,'w') as out:shutil.copyfileobj(inp,out,1024*256)
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)


def trend_rows(snapshot,grain,fill=False):
    """Calendar bins use the selected zone; short bins are real elapsed intervals.
    Unobserved bins remain None, not zero. Repeated wall times retain UTC offsets.
    """
    tz=report_zone(snapshot.scope.zone);bins={};ids=defaultdict(set)
    def key(dt):
        wall=dt.astimezone(tz)
        if grain=='day':return wall.date()
        if grain=='month':return wall.date().replace(day=1)
        step=300 if grain=='5m' else 3600
        # Local offset aligns labels for zones with half/quarter-hour offsets.
        off=int(wall.utcoffset().total_seconds());return ((int(dt.timestamp())+off)//step)*step-off
    for e in snapshot.events:
        k=key(e.when);z=bins.setdefault(k,[0,0,0]);z[0]+=e.coins;z[1]+=e.qty;z[2]+=1
        if e.uid:ids[k].add(e.uid)
    if fill and (bins or (snapshot.scope.start and snapshot.scope.end)):
        first=key(snapshot.scope.start) if snapshot.scope.start else min(bins)
        last=key(snapshot.scope.end-timedelta(microseconds=1)) if snapshot.scope.end else max(bins)
        # Short intervals are elapsed; daily/monthly bins advance calendar days.
        k=first;limit=0
        while k<=last and limit<2000:
            bins.setdefault(k,[None,None,None]);limit+=1
            if grain=='day':k+=timedelta(days=1)
            elif grain=='month':k=(k.replace(day=28)+timedelta(days=4)).replace(day=1)
            else:k+=300 if grain=='5m' else 3600
    rows=[];running=0;seen_labels=Counter()
    for k in sorted(bins):
        wall=datetime.combine(k,datetime.min.time()) if isinstance(k,date) else datetime.fromtimestamp(k,UTC).astimezone(tz).replace(tzinfo=None)
        label=wall.strftime('%Y/%m' if grain=='month' else '%m/%d' if grain=='day' else '%m/%d %H:%M')
        seen_labels[label]+=1;rows.append([k,wall,label,*bins[k],len(ids[k]) if bins[k][0] is not None else None])
    for r in rows:
        if seen_labels[r[2]]>1:
            if isinstance(r[0],date):r[2]=r[1].strftime('%Y/%m/%d')
            else:r[2]+=' '+offset_label(datetime.fromtimestamp(r[0],UTC),snapshot.scope.zone)
        running+=r[3] or 0;r.append(running)
    return rows


def coverage_flags(snapshot,grain,rows):
    """Mark bins intersecting known source-side connection incidents.
    A mark means a logged risk, not proof that platform events were lost.
    """
    tz=report_zone(snapshot.scope.zone);intervals=[]
    for src in snapshot.sources:
        for inc in src.get('incident_ranges',[]):
            if incident_category(inc)!='coverage':continue
            a=parse_time(inc.get('start'));b=parse_time(inc.get('end'))
            if a is None:continue
            if b is None:b=parse_time(src.get('ended') or snapshot.frozen) if inc.get('active') else a
            if b is None or b<a:b=a
            b=max(b,a+timedelta(microseconds=1))
            if snapshot.scope.start:a=max(a,snapshot.scope.start)
            if snapshot.scope.end:b=min(b,snapshot.scope.end)
            if a<b:intervals.append((a,b))
    intervals.sort();merged=[]
    for a,b in intervals:
        if merged and a<=merged[-1][1]:merged[-1]=(merged[-1][0],max(b,merged[-1][1]))
        else:merged.append((a,b))
    flags=[];i=0
    for row in rows:
        k=row[0]
        if grain in ('day','month'):
            a=datetime.combine(k,datetime.min.time(),tz).astimezone(UTC)
            nxt=k+timedelta(days=1) if grain=='day' else (k.replace(day=28)+timedelta(days=4)).replace(day=1)
            b=datetime.combine(nxt,datetime.min.time(),tz).astimezone(UTC)
        else:
            a=datetime.fromtimestamp(k,UTC);b=a+timedelta(seconds=300 if grain=='5m' else 3600)
        while i<len(merged) and merged[i][1]<=a:i+=1
        flags.append(i<len(merged) and merged[i][0]<b)
    return flags


def reconciliation(snapshot,a):
    """Recompute ledger totals via independent Counters, not Bucket.add."""
    users=defaultdict(lambda:[0,0,0]);gifts=defaultdict(lambda:[0,0,0]);pairs=defaultdict(lambda:[0,0,0]);sessions=defaultdict(lambda:[0,0,0]);ids=set();gids=set()
    for e in snapshot.events:
        vals=(e.qty,e.coins,1)
        for mapping,k in ((users,e.user_key),(gifts,e.gift_key),(pairs,(e.user_key,e.gift_key)),(sessions,e.session_key)):
            for i,v in enumerate(vals):mapping[k][i]+=v
        if e.uid:ids.add(e.uid)
        if e.gid:gids.add(e.gid)
    expected=lambda m:{k:tuple(v) for k,v in m.items()};actual=lambda m:{k:(v.qty,v.coins,v.count) for k,v in m.items()}
    checks={
        '事件数量':sum(x.count for x in a['pairs'].values())==len(snapshot.events),
        '事件金币':a['total']==sum(e.unit*e.qty for e in snapshot.events),
        '事件个数':a['qty']==sum(e.qty for e in snapshot.events),
        '用户汇总':actual(a['users'])==expected(users),
        '礼物汇总':actual(a['gifts'])==expected(gifts),
        '用户礼物组合':actual(a['pairs'])==expected(pairs),
        '时间分组':sum(v[0] for v in a['times'].values())==a['total'] and sum(v[1] for v in a['times'].values())==a['qty'] and sum(v[2] for v in a['times'].values())==len(snapshot.events),
        '场次汇总':all((s.get('quantity'),s.get('coins'),s.get('events'))==tuple(sessions[s['key']]) for s in snapshot.sources if s['result']!='unavailable'),
        '实际单价':all(e.unit>=0 and e.qty>0 for e in snapshot.events),
        '已识别用户人数':len(ids)==snapshot.summary()['senders'],
        '已识别礼物数量':len(gids)==snapshot.summary()['gifts'],
        '选定范围':all((not snapshot.scope.start or e.when>=snapshot.scope.start) and (not snapshot.scope.end or e.when<snapshot.scope.end) for e in snapshot.events),
        '源事件身份':len({k for e in snapshot.events for k in event_keys(e,snapshot.scope.target)})==sum(len(event_keys(e,snapshot.scope.target)) for e in snapshot.events),
    }
    # Conflicts are already quarantined; distinct surviving identities must not overlap.
    if not all(checks.values()):raise ReportError('RECONCILIATION_FAILED: '+','.join(k for k,v in checks.items() if not v))
    return checks


def save_report(snapshot,lang,path,*,names=None,agg=None,cancel=None,software_version='3.25.2'):
    if lang not in ('zh','ja','en'):raise ReportError('INVALID_LANGUAGE')
    t=lambda s:tr(lang,s);a=agg or aggregate(snapshot,cancel);names=names or {};u=a['users'];g=a['gifts'];p=a['pairs'];us=a['us'];gs=a['gs'];total=a['total'];qty=a['qty']; summary=snapshot.summary();all_names=sheet_names(lang)
    zone=snapshot.scope.zone;tz=report_zone(zone);raw_local=local
    def loc(v,tz_override=tz):return raw_local(v,tz_override)
    def dt_text(v,seconds=True):return human_time(v,zone,seconds)
    def dt_cell(v):return loc(parse_time(v)) if v else None
    def range_text(a,b,seconds=False):return human_range(a,b,zone,seconds)
    zone_name=t({'Asia/Tokyo':'日本时间','Asia/Shanghai':'中国时间','UTC':'协调世界时'}.get(zone,zone))
    instants=[e.when for e in snapshot.events]+[x for x in (snapshot.scope.start,snapshot.scope.end,parse_time(snapshot.frozen)) if x]
    instants.extend(x for src in snapshot.sources for x in (parse_time(src.get('started')),parse_time(src.get('ended')),parse_time(src.get('first')),parse_time(src.get('last'))) if x)
    offsets=sorted({offset_label(x,zone) for x in instants}) or [offset_label(datetime.now(UTC),zone)]
    zone_label=zone_name+' ('+' / '.join(offsets)+')'
    variable_offset=len(offsets)>1
    def setup_report(ws,title,note,ncols,home=None,t=t):
        setup(ws,title,note+'  ·  '+zone_label,ncols,home,t);ws.row_dimensions[2].height=40
    def health_text(s):return t('源档案标记不完整' if s.get('integrity')=='incomplete' else '源档案标记降级' if s.get('integrity')=='degraded' else '在播快照' if s.get('integrity')=='live' else '源档案标记完整' if s.get('integrity') in ('complete','full') else '未验证')
    checks=reconciliation(snapshot,a)
    classification=quality_summary(snapshot.sources);quality_counts=classification['incidents'];repeat_stats=participation(snapshot.events,zone)
    categories={'coverage':'连接覆盖风险','treasure':'宝箱已知开发遗留限制','gift':'礼物相关异常','pipeline':'处理或存储异常','other':'其他或未分类异常'}
    incident_labels={'DISCONNECT':'采集连接中断','SOURCE_NOT_HEALTHY':'数据来源健康异常','TREASURE_AMOUNT_MISSING':'宝箱金额未取得'}
    all_times=t('所选场次的全部时间' if snapshot.scope.mode in ('single','multi') else '全部可用时间')
    frac=lambda n,d:n/d if d else None
    un=lambda k:u[k].latest.nickname or u[k].latest.handle or u[k].latest.uid or t('未知用户（未归并）')
    handle=lambda k:'@'+u[k].latest.handle.lstrip('@') if u[k].latest.handle else ''
    en_freq=Counter(a['en'].get(k,'') for k in gs);info={k:name_info(k,a,lang,names,t,en_freq[a['en'].get(k,'')]==1) for k in gs};display_freq=Counter(x[0] for x in info.values());gn=lambda k:info[k][0]+(' ['+(g[k].latest.gid or k)+']' if display_freq[info[k][0]]>1 else '');en=lambda k:a['en'].get(k,'');gr=rankmap(gs,g);ur=rankmap(us,u)
    # The normal workbook API stores cells in memory. Preflight estimates the
    # populated cells (sparse matrices included); fail explicitly rather than OOM.
    estimated=len(snapshot.events)*24+len(us)*(13+8+8*max(1,math.ceil(len(gs)/MATRIX_GIFTS)))+len(gs)*16+len(p)*36+max((len(x) for x in a['by_user'].values()),default=0)*7
    if 2*len(us)*len(gs)>MAX_PAIR_CELLS:raise ReportError('RESOURCE_LIMIT_MATRIX')
    if estimated>MAX_RENDER_CELLS:raise ReportError('RESOURCE_LIMIT_RENDER')
    def fields(s):return [t(k) for k in s.split('|')]
    wb=Workbook();wb.remove(wb.active);sheets=[wb.create_sheet(n) for n in all_names[:11 if len(snapshot.sessions)>1 else 10]]
    home,lookup,rank,byuser,grank,bygift,qmat,cmat,events,notes=sheets[:10]
    for s in sheets[1:]:s.sheet_properties.tabColor='A9C3CA'
    def build_table(base,title,subtitle,fs,rows,widths,key,**kw):
        # bounded sheets retain all rows. Parts are additional visible sheets.
        for offset in range(0,max(1,len(rows)),MAX_ROWS):
            ws=base if offset==0 else wb.create_sheet((base.title[:23]+f' {offset//MAX_ROWS+1:03}'))
            setup_report(ws,title,subtitle,len(fs),home.title,t);table(ws,fs,rows[offset:offset+MAX_ROWS],widths,key+str(offset//MAX_ROWS),cancel=cancel,**kw)
    cumulative=0; ranks=[]; detail=[]; reverse=[]; giftrows=[]
    for k in us:
        b=u[k];cumulative+=b.coins;ranks.append((ur[k],un(k),handle(k),b.coins,frac(b.coins,total),b.qty,len(a['by_user'][k]),frac(cumulative,total),b.count,loc(b.first),loc(b.last),b.latest.uid,len(b.bins)))
        for j in a['by_user'][k]:
            x=p[k,j];detail.append((ur[k],un(k),handle(k),gn(j),x.price,x.qty,x.coins,frac(x.coins,b.coins),x.count,loc(x.first),loc(x.last),b.latest.uid,g[j].latest.gid,en(j),info[j][1]))
    for j in gs:
        b=g[j];giftrows.append((gr[j],gn(j),b.price,b.qty,b.coins,frac(b.coins,total),sum(bool(u[k].latest.uid) for k in a['by_gift'][j]),b.count,en(j),b.latest.gid,info[j][1],t('有效') if j in a['ja'] else t('缺失') if not b.latest.ja else t('异常')))
        for k in a['by_gift'][j]:
            x=p[k,j];reverse.append((gn(j),un(k),handle(k),x.price,x.qty,x.coins,frac(x.coins,b.coins),x.count,loc(x.first),loc(x.last),u[k].latest.uid,b.latest.gid))
    build_table(rank,rank.title,t('每行是一位送礼者；按金币降序，等额并列。'),fields('排名|昵称|账号|金币|金币占比|礼物个数|礼物种类|累计金币占比|采集记录数|首次送礼 JST|最后送礼 JST|用户ID|活跃5分钟区间数'),ranks,[9,32,24,15,14,13,13,16,14,25,25,24,18],'SenderRank',pcts=(5,8),dates=(10,11))
    build_table(byuser,byuser.title,t('每行是一位送礼者的一种礼物。'),fields('排名|昵称|账号|礼物|单价（金币）|个数|金币|个人金币占比|采集记录数|首次送礼 JST|最后送礼 JST|用户ID|礼物ID|英文源名|名称来源'),detail,[9,32,23,28,17,12,15,18,14,25,25,24,21,28,20],'SenderGift',pcts=(8,),dates=(10,11))
    build_table(grank,grank.title,t('每行一种礼物；各礼物去重人数不能直接相加。'),fields('排名|礼物|单价（金币）|个数|金币|金币占比|送礼人数|采集记录数|英文源名|礼物ID|名称来源|日文源名状态'),giftrows,[9,29,19,13,16,15,15,15,28,21,22,20],'GiftRank',pcts=(6,))
    build_table(bygift,bygift.title,t('筛选礼物即可反查送礼者。'),fields('礼物|昵称|账号|单价（金币）|个数|金币|该礼物金币占比|采集记录数|首次送礼 JST|最后送礼 JST|用户ID|礼物ID'),reverse,[29,32,23,19,13,15,20,15,25,25,24,21],'GiftSender',pcts=(7,),dates=(9,10))
    # All-gift totals stay visible while browsing each narrower part; subtotals
    # are labelled explicitly. Group quantity/coin parts together in tab order.
    matrix_groups=[];matrix_totals={}
    for base,attr in ((qmat,'qty'),(cmat,'coins')):
        parts=[];part_sum=0;split=len(gs)>MATRIX_GIFTS
        for off in range(0,max(1,len(gs)),MATRIX_GIFTS):
            gg=gs[off:off+MATRIX_GIFTS];ws=base if off==0 else wb.create_sheet(base.title[:23]+f' {off//MATRIX_GIFTS+1:03}');parts.append(ws)
            setup_report(ws,ws.title,t('空白或短横线表示没有已采集记录，不代表平台没有活动。')+f' · {off//MATRIX_GIFTS+1}/{max(1,math.ceil(len(gs)/MATRIX_GIFTS))}',5+len(gg),home.title,t)
            reserved=set(fields('昵称|账号|合计|用户ID|全部礼物合计|分表小计'));used=set(reserved);gh=[]
            for i,j in enumerate(gg):
                label=gn(j)
                if label in used:label+=f' [{g[j].latest.gid or i+off+1}]'
                while label in used:label+=' · '+str(i+off+1)
                used.add(label);gh.append(label)
            hs=fields('昵称|账号|全部礼物合计|分表小计' if split else '昵称|账号|合计')+gh+fields('用户ID');heads(ws,4,hs)
            for j in range(1,len(hs)+1):ws.column_dimensions[col(j)].width=32 if j==1 else 24 if j in (2,len(hs)) else 17
            start_col=5 if split else 4;idx={j:start_col+i for i,j in enumerate(gg)}
            for r,k in enumerate(us,5):
                if r%1000==0:check_cancel(cancel)
                vals={j:getattr(p[k,j],attr) for j in a['by_user'][k] if j in idx};subtotal=sum(vals.values());part_sum+=subtotal
                put(ws,r,1,un(k));put(ws,r,2,handle(k));put(ws,r,3,getattr(u[k],attr) if split else subtotal);put(ws,r,len(hs),u[k].latest.uid)
                if split:put(ws,r,4,subtotal)
                for j,v in vals.items():put(ws,r,idx[j],v)
            rr=5+len(us);put(ws,rr,1,t('合计'),font=Font(bold=True,color=TEAL));subtotal=sum(getattr(g[j],attr) for j in gg);put(ws,rr,3,(qty if attr=='qty' else total) if split else subtotal)
            if split:put(ws,rr,4,subtotal)
            for j in gg:put(ws,rr,idx[j],getattr(g[j],attr))
            ws.freeze_panes=f'{col(start_col)}5';ws.auto_filter.ref=f'A4:{col(len(hs))}{max(4,rr-1)}';ws.print_area=f'A1:{col(len(hs))}{rr}';ws.page_setup.fitToWidth=0;ws.print_title_cols=f'A:{col(start_col-1)}'
            if us:
                tab=Table(displayName=('QtyMatrix' if attr=='qty' else 'CoinMatrix')+str(off//MATRIX_GIFTS),ref=ws.auto_filter.ref);tab.tableStyleInfo=TableStyleInfo(name='TableStyleLight1',showRowStripes=False);ws.add_table(tab)
        for i,ws in enumerate(parts):
            if i:link(put(ws,3,2,t('前一分表')),parts[i-1].title)
            if i+1<len(parts):link(put(ws,3,3,t('后一分表')),parts[i+1].title)
        matrix_groups.append(parts);matrix_totals[attr]=part_sum
    checks['数量矩阵']=matrix_totals['qty']==qty;checks['金币矩阵']=matrix_totals['coins']==total
    checks['双向明细']=len(detail)==len(reverse)==len(p) and sum(r[5] for r in detail)==sum(r[4] for r in reverse)==qty and sum(r[6] for r in detail)==sum(r[5] for r in reverse)==total
    if not all(checks.values()):raise ReportError('MATRIX_OR_DETAIL_RECONCILIATION_FAILED')
    erows=[]
    for e in snapshot.events:
        erows.append((loc(e.platform),e.nickname,'@'+e.handle.lstrip('@') if e.handle else '',gn(e.gift_key),e.unit,e.qty,e.coins,loc(e.captured),e.uid,e.gid,e.msg,e.en,e.ja,e.room,e.session,loc(e.platform,UTC),e.raw_time,e.raw_capture,t('有效') if valid_ja(e.ja) else t('异常') if e.ja else t('缺失'),loc(e.when),t('平台事件') if e.platform else t('采集回退'),t(STATUS.get(e.source,e.source)),e.line,e.canonical)+((offset_label(e.when,zone),) if variable_offset else ()))
    build_table(events,events.title,t('每行一条已计入礼物事件；记录数不等于点击次数。'),fields('平台事件时间 JST|昵称|账号|礼物|单价（金币）|个数|金币|采集时间 JST|用户ID|礼物ID|消息ID|英文源名|日文源名|房间ID|采集场次ID|平台事件时间 UTC|原始事件时间戳|原始采集时间（文本）|日文源名状态|统计时间 JST|时间来源|来源|行号')+['Canonical ID']+([t('时区偏移')] if variable_offset else []),erows,[26,32,24,27,17,12,15,26,24,21,24,26,26,24,40,26,22,34,19,26,19,19,12,30]+([16] if variable_offset else []),'GiftEvent',dates=(1,8,16,20))
    for ws in wb.worksheets:
        if ws is events or ws.title.startswith(events.title[:23]+' '):
            for c in ('Q','R'):ws.column_dimensions[c].hidden=True
    # Notes are visible; hidden technical columns are deliberately separated
    # from sortable tables to ensure stable lookup references.
    setup_report(notes,notes.title,t('固定快照。可筛选、排序、查询；不要编辑数据，重新生成可更新。'),8,home.title,t);notes.column_dimensions['A'].width=44;notes.column_dimensions['B'].width=92
    nr=4
    def note(k,v):
        nonlocal nr
        data_row(notes,nr,[t(k),v]);notes.row_dimensions[nr].height=max(20, min(110, 16*max(math.ceil(len(t(k))/36),math.ceil(len(str(v or ''))/70),1)));nr+=1
    def section(s):
        nonlocal nr
        merge(notes,nr,1,2,t(s),Font(bold=True,size=12,color=WHITE),NAVY);nr+=1
    section('元数据');note('报告版本',VERSION);note('软件版本',software_version);note('主播',snapshot.scope.target);note('模式',t(MODE[snapshot.scope.mode]));note('报告时区',zone_label+' · '+zone);note('请求开始 JST',loc(snapshot.scope.start) or all_times);note('请求结束 JST（不含）',loc(snapshot.scope.end) or all_times);note('冻结时间 JST',dt_cell(snapshot.frozen));note('统计时间 JST',range_text(summary['first'],summary['last'],True));note('纳入采集会话',summary['session_count']);note('有礼物记录的会话',summary['observed_sessions']);note('已识别平台直播间',summary['observed_rooms']);section('质量检查')
    note('数量核对差额',sum(x.qty for x in p.values())-qty);note('金币核对差额',sum(x.coins for x in p.values())-total)
    for key,label in QUALITY.items():note(label,snapshot.quality[key])
    section('数据质量摘要')
    for category,label in categories.items():note(label,quality_counts.get(category,0))
    note('分类异常记录（源档案）',t('源档案近期及活动异常，不代表完整异常历史；可能超出所选时间。'))
    note('采集完整性',t('礼物金额按已取得事件统计；连接或处理异常可能影响覆盖，无法验证平台完整性。'))
    note('礼物相关风险会话',classification['sessions'].get('gift_relevant',0));note('仅记录宝箱异常的会话',classification['sessions'].get('treasure_only_logged',0));note('未分类风险会话',classification['sessions'].get('unclassified',0))
    note('宝箱已知开发遗留限制',t('宝箱功能的已知开发遗留限制；不单独作为礼物采集质量降级依据。原始整体质量状态仍保留。'))
    section('独立数据对账')
    for label,ok in checks.items():note(label,t('通过') if ok else t('失败'))
    section('数据字典')
    for k in ['礼物金币 = 事件实际单价 × 数量；变价显示范围。','排名按金币降序并列；累计占比基于固定排序。','仅统计已采集礼物，宝箱、点赞、积分与实际收入不计入。','开始含、结束不含；无记录不等于无活动。','未识别用户与礼物分别保留，不按昵称或翻译合并。','不可将各场次送礼人数相加；合并时按稳定用户ID重新去重。','中文名称为参考译名，不代表官方确认。','报告为固定快照；源文件及历史数据库保持只读。','峰值仅基于已取得记录，非连续覆盖不能验证。','采集会话不等于平台直播间。','历史数据库时间为观察范围，不是官方开播及结束时间。','各会话独立去重，场次独立报告之和可能大于合并报告。','礼物ID区分同名礼物','原始追溯字段可展开查看。']:note(k,'')
    section('来源场次')
    for src in snapshot.sources:
        note('采集场次ID',src['sid']);note('来源',t(STATUS.get(src['status'],src['status'])));note('状态',t(STATUS.get(src['result'],src['result'])));note('起始 JST',dt_cell(src['started']));note('结束 JST',dt_cell(src['ended']));note('金币',src.get('coins'));note('采集记录数',src.get('events'));note('采集完整性',health_text(src));note('已记录近期异常',src.get('incidents'));note('范围内有效候选事件指纹 SHA-256',src.get('fingerprint',''))
        for inc in src.get('incident_ranges',[]):
            code=inc['code'];label=incident_labels.get(incident_code(inc),categories[incident_category(inc)])
            note(label,range_text(inc['start'],inc['end'],True) if inc['end'] else dt_text(inc['start'])+' · '+t('未记录恢复时间'));put(notes,nr-1,4,code);put(notes,nr-1,5,inc.get('source',''))
        # Technical error detail is retained in a hidden audit column.
        if src.get('error'):
            note('警告与限制',t('源档案读取失败，技术详情可展开查看。'));put(notes,nr-1,4,src['error'])
    notes.column_dimensions['D'].hidden=True;notes.column_dimensions['E'].hidden=True;put(notes,3,4,t('技术追溯信息'));put(notes,3,5,t('来源'))
    section('警告与限制')
    for w in snapshot.warnings:
        label=t(w);note('来源',label if label!=w or w in TRANS else t('来源警告，技术详情可展开查看。'))
        if label==w and w not in TRANS:put(notes,nr-1,4,w)
    notes.print_area=f'A1:B{nr-1}';notes.freeze_panes='A4'
    if len(sheets)>10:
        sr=sheets[10];rr=[(src['sid'],', '.join(src.get('room_ids',[])) or src['room'],dt_cell(src['started']),dt_cell(src['ended']),t(STATUS.get(src['status'],src['status'])),t(STATUS.get(src['result'],src['result'])),src.get('events'),src.get('senders'),src.get('quantity'),src.get('coins'),dt_cell(src.get('first')),dt_cell(src.get('last')),t('源档案读取失败，技术详情可展开查看。') if src.get('error') else '',health_text(src),src.get('incidents')) for src in snapshot.sources]
        build_table(sr,sr.title,t('不可将各场次送礼人数相加；合并时按稳定用户ID重新去重。'),fields('采集场次ID|房间ID|起始 JST|结束 JST|来源|状态|采集记录数|送礼人数|礼物个数|金币|已计入首条记录 JST|已计入末条记录 JST|警告与限制|采集完整性|已记录近期异常'),rr,[44,25,25,25,23,20,16,16,16,17,25,25,40,28,18],'SessionBreakdown',dates=(3,4,11,12))
    # Lookup uses numeric index + exact option equality; no wildcard lookup and
    # no fixed two-digit width. Hidden columns contain only report-owned data.
    setup_report(lookup,lookup.title,t('选择昵称和账号，查看该用户实际送出的礼物。'),7,home.title,t)
    for j,w in enumerate([31,15,15,18,16,17,16],1):lookup.column_dimensions[col(j)].width=w
    lookup.row_dimensions[4].height=30;put(lookup,4,1,t('选择送礼者'));lookup.merge_cells('B4:G4');put(lookup,4,2,'',fill='E1F2F3',font=Font(color=TEAL,bold=True,size=12));
    # A: visible metadata; hidden J:Q user index and S:Y pair list on Notes.
    lookup_headers=['Key','Choice','Nickname','Account','Coins','Units','Types','Offset'];
    for j,v in enumerate(lookup_headers,10):put(notes,1,j,v)
    offset=2;options=[]
    for i,k in enumerate(us,1):
        if i%1000==0:check_cancel(cancel)
        choice=f'{i} | {un(k)} | {handle(k)}';options.append(choice)
        for j,v in enumerate([i,choice,un(k),handle(k),u[k].coins,u[k].qty,len(a['by_user'][k]),offset],10):put(notes,i+1,j,v)
        for gift in a['by_user'][k]:
            b=p[k,gift];vals=[gn(gift),b.qty,b.coins,b.price,frac(b.coins,u[k].coins),b.count,en(gift)]
            for j,v in enumerate(vals,19):put(notes,offset,j,v)
            offset+=1
    for j in range(10,26):notes.column_dimensions[col(j)].hidden=True
    n=len(us);maxgift=max((len(x) for x in a['by_user'].values()),default=0);last=max(2,n+1);pairlast=max(2,offset-1);ref="'"+notes.title.replace("'","''")+"'!"
    if n:
        wb.defined_names.add(DefinedName('ReportSenders',attr_text=f"{ref}$K$2:$K${last}"));dv=DataValidation(type='list',formula1='ReportSenders',allow_blank=True,showErrorMessage=True,error=t('未选择或未找到'));lookup.add_data_validation(dv);dv.add(lookup['B4']);put(lookup,4,2,options[0],fill='E1F2F3',font=Font(color=TEAL,bold=True,size=12))
    lookup.column_dimensions['I'].hidden=True;lookup.column_dimensions['J'].hidden=True
    formula(lookup,4,9,'=IFERROR(VALUE(LEFT(B4,FIND(" | ",B4)-1)),0)')
    formula(lookup,5,9,f'=IF(AND(I4>=1,I4<={n}),IFERROR(IF(INDEX({ref}$K$2:$K${last},I4)=B4,I4,0),0),0)')
    formula(lookup,6,9,f'=IF(I5>0,INDEX({ref}$Q$2:$Q${last},I5),0)')
    lookup.merge_cells('A5:G5');formula(lookup,5,1,f'=IF(I5>0,INDEX({ref}$L$2:$L${last},I5)&" · "&INDEX({ref}$M$2:$M${last},I5),"{t("未选择或未找到")}")');lookup.row_dimensions[5].height=30
    for c,label,src in [(1,'个人金币','N'),(3,'礼物个数','O'),(5,'礼物种类','P')]:
        merge(lookup,7,c,c+1,t(label),Font(color=GRAY,size=10));lookup.merge_cells(start_row=8,start_column=c,end_row=8,end_column=c+1);cell=formula(lookup,8,c,f'=IF(I5>0,INDEX({ref}${src}$2:${src}${last},I5),"")',NUM);cell.font=Font(size=24,bold=True,color=TEAL if c==1 else NAVY);cell.alignment=Alignment(horizontal='left',vertical='center')
    lookup.row_dimensions[8].height=36;heads(lookup,11,fields('礼物|个数|金币|单价（金币）|个人金币占比|采集记录数|英文源名'))
    for idx in range(maxgift):
        r=12+idx
        for j in range(1,8):
            sc=col(18+j);expr=f'INDEX({ref}${sc}$2:${sc}${pairlast},$I$6+{idx}-1)';expr=f'IF({expr}="","",{expr})' if j in (1,7) else expr;formula(lookup,r,j,f'=IF($I$5>0,IF({idx}<INDEX({ref}$P$2:$P${last},$I$5),IFERROR({expr},""),""),"")',PCT if j==5 else NUM if j in (2,3,4,6) else None)
        lookup.row_dimensions[r].height=30
        for j in range(1,8):lookup.cell(r,j).fill=solid(PALE if idx%2==0 else WHITE)
    r=12+maxgift;put(lookup,r,1,t('合计'),font=Font(bold=True,color=TEAL));formula(lookup,r,2,'=IF(I5>0,C8,"")',NUM);formula(lookup,r,3,'=IF(I5>0,A8,"")',NUM);lookup.freeze_panes='A12';lookup.print_area=f'A1:G{r}'
    # Initial lookup cache is exactly the selected first user's data, while
    # original formulas remain editable/recalculable when selection changes.
    cache={'I4':1 if n else 0,'I5':1 if n else 0,'I6':2 if n else 0,'A5':un(us[0])+' · '+handle(us[0]) if n else t('未选择或未找到'),'A8':u[us[0]].coins if n else '', 'C8':u[us[0]].qty if n else '', 'E8':len(a['by_user'][us[0]]) if n else ''}
    for i in range(maxgift):
        vals=['']*7
        if n and i<len(a['by_user'][us[0]]):
            k=us[0];gift=a['by_user'][k][i];b=p[k,gift];vals=[gn(gift),b.qty,b.coins,b.price,frac(b.coins,u[k].coins),b.count,en(gift)]
        for j,v in enumerate(vals,1):cache[f'{col(j)}{12+i}']=v
    cache[f'B{r}']=u[us[0]].qty if n else '';cache[f'C{r}']=u[us[0]].coins if n else ''
    if offset-2!=len(p) or len(options)!=len(us):raise ReportError('LOOKUP_RECONCILIATION_FAILED')
    note('查询索引',t('通过'));notes.print_area=f'A1:B{nr-1}'
    # Overview: compact first screen + professional detail below. Native charts.
    setup_report(home,snapshot.scope.target+'  |  '+t('直播礼物分析报告'),(range_text(summary['first'],summary['last']) if summary['first'] else t('无有效礼物记录'))+'  ·  '+t('已采集阶段数据')+f'  ·  V{VERSION}',13,t=t)
    for j,w in enumerate([7,10,10,11,12,10,2,7,10,10,11,12,10],1):home.column_dimensions[col(j)].width=w
    for rr,hh in {1:30,2:30,3:35,6:7,7:25,8:5,9:23,13:5,14:23,15:25,21:21,22:5}.items():home.row_dimensions[rr].height=hh
    left=Alignment(horizontal='left',vertical='center',wrap_text=True)
    requested=range_text(snapshot.scope.start,snapshot.scope.end) if snapshot.scope.start else all_times;meta=t(MODE[snapshot.scope.mode])+' · '+t('请求范围')+': '+requested+' · '+t('纳入采集会话')+f' {summary["session_count"]} · '+t('已识别平台直播间')+f' {summary["observed_rooms"]}'+' · '+t('冻结时间 JST')+': '+dt_text(snapshot.frozen,False);merge(home,3,1,13,meta,Font(size=10,color=GRAY),align=left)
    for c,end,label,val in [(1,3,'礼物总价值（金币）',total),(4,6,'已识别送礼人数',summary['senders']),(8,10,'收到礼物总个数',qty),(11,13,'已识别礼物种类',summary['gifts'])]:
        merge(home,4,c,end,t(label),Font(size=11,color=GRAY),PALE);merge(home,5,c,end,val,Font(size=27,bold=True,color=TEAL if c==1 else NAVY),PALE,align=left)
    home.row_dimensions[4].height=27;home.row_dimensions[5].height=36
    for c,end,s in [(1,4,lookup),(5,9,byuser),(10,13,bygift)]:link(merge(home,7,c,end,s.title,fill='E1F2F3'),s.title)
    merge(home,9,1,13,t('贡献集中度／三个维度'),Font(bold=True,size=13,color=NAVY));peak=a['peak'];known_us=[k for k in us if u[k].latest.uid];top10=sum(u[k].coins for k in known_us[:10]);high=a['price_groups'][3][1]
    for c,end,label,val in [(1,4,'前10位送礼者',frac(top10,total)),(5,9,'单价1,000金币及以上',frac(high,total)),(10,13,'最高相邻10分钟区间',frac(peak[1],total) if peak else None)]:
        merge(home,10,c,end,t(label),Font(size=10,color=GRAY));x=merge(home,11,c,end,val if val is not None else t('不适用'),Font(size=23,bold=True,color=NAVY),align=left);x.number_format=PCT
    home.row_dimensions[10].height=25;home.row_dimensions[11].height=32
    peaktext=t('峰值仅基于已取得记录，非连续覆盖不能验证。')
    if peak:peaktext=range_text(datetime.fromtimestamp(peak[0]*300,UTC),datetime.fromtimestamp((peak[0]+2)*300,UTC))+f' · {peak[1]:,} '+t('金币')+' · '+t('两个固定5分钟区间之和')+' · '+peaktext
    merge(home,12,1,13,peaktext,Font(size=9,color=GRAY));home.row_dimensions[12].height=29
    for c,end,title in [(1,6,'送礼者 TOP 5 · 金币排序'),(8,13,'礼物 TOP 5 · 金币排序')]:merge(home,14,c,end,t(title),Font(size=12,bold=True,color=NAVY))
    for j,h in [(1,'排名'),(2,'昵称'),(5,'金币'),(6,'金币占比'),(8,'排名'),(9,'礼物'),(12,'金币'),(13,'金币占比')]:put(home,15,j,t(h),font=Font(size=9,bold=True,color=GRAY))
    for i in range(5):
        r=16+i;home.row_dimensions[r].height=34;stripe=PALE if i%2==0 else WHITE
        for j in [1,2,3,4,5,6,8,9,10,11,12,13]:home.cell(r,j).fill=solid(stripe)
        if i<len(us):
            k=us[i];put(home,r,1,ur[k],fill=stripe,align=Alignment(horizontal='center',vertical='center'));merge(home,r,2,4,un(k)+'\n'+handle(k),Font(size=10,color=INK),fill=stripe,align=left);put(home,r,5,u[k].coins,fill=stripe,font=Font(size=11,bold=True,color=NAVY));put(home,r,6,frac(u[k].coins,total),fill=stripe,fmt=PCT)
            if len(un(k))>35:home.row_dimensions[r].height=48
        if i<len(gs):
            k=gs[i];put(home,r,8,gr[k],fill=stripe,align=Alignment(horizontal='center',vertical='center'));merge(home,r,9,11,gn(k)+('\n'+en(k) if en(k) and en(k)!=gn(k) else ''),Font(size=10,color=INK),fill=stripe,align=left);put(home,r,12,g[k].coins,fill=stripe,font=Font(size=11,bold=True,color=NAVY));put(home,r,13,frac(g[k].coins,total),fill=stripe,fmt=PCT)
    for c in ['F','M']:home.conditional_formatting.add(f'{c}16:{c}20',DataBarRule(start_type='num',start_value=0,end_type='num',end_value=1,color=BLUE,showValue=True))
    link(merge(home,21,1,6,rank.title),rank.title);link(merge(home,21,8,13,grank.title),grank.title)
    known_issues=' · '.join(t(label)+f' {quality_counts.get(k,0)}' for k,label in categories.items() if quality_counts.get(k,0))
    health_warning=t('源档案整体质量')+': '+t('采集完整性异常会话')+f' {snapshot.quality["incomplete_sources"]}'+' · '+t('采集完整性未验证会话')+f' {snapshot.quality["unverified_sources"]}'
    if known_issues:health_warning+='\n'+t('分类异常记录（源档案）')+': '+known_issues
    if quality_counts.get('treasure'):health_warning+='\n'+t('宝箱遗留限制不等于礼物遗漏。')
    health_warning+='\n'+t('已采集快照；不代表完整直播结算。金币不等于实际收入。')
    merge(home,23,1,13,health_warning,Font(size=10,color='9A5714' if snapshot.quality['incomplete_sources'] else GRAY));home.row_dimensions[23].height=82 if quality_counts.get('treasure') else 65 if known_issues else 40;link(merge(home,24,1,13,t('查看采集质量')),notes.title);home.row_dimensions[3].height=42
    known=[u[k].coins for k in us if u[k].latest.uid]
    for c,end,label,val in [(1,4,'平均金币／已识别送礼者',mean(known) if known else None),(5,9,'金币中位数／已识别送礼者',median(known) if known else None),(10,13,'前3位送礼者金币占比',frac(sum(u[k].coins for k in known_us[:3]),total))]:
        merge(home,25,c,end,t(label),Font(size=10,color=GRAY));x=merge(home,26,c,end,val if val is not None else t('不适用'),Font(size=18,bold=True,color=NAVY));x.number_format=PCT if c==10 else '#,##0.0'
    # Data tables beside native charts. Chart sources hidden to the right;
    # chart visibility explicitly includes hidden cells.
    merge(home,29,1,13,t('累计贡献曲线'),Font(size=13,bold=True,color=NAVY));put(home,30,15,t('排名'));put(home,30,16,t('累计金币占比'));cum=0
    for i,k in enumerate(us,31):cum+=u[k].coins;put(home,i,15,i-30);put(home,i,16,frac(cum,total),fmt=PCT)
    c=LineChart();c.add_data(Reference(home,min_col=16,min_row=30,max_row=max(31,30+len(us))),titles_from_data=True);c.set_categories(Reference(home,min_col=15,min_row=31,max_row=max(31,30+len(us))));c.y_axis.scaling.min=0;c.y_axis.scaling.max=1;c.y_axis.numFmt=PCT;c.legend=None;c.visible_cells_only=False;c.width=23;c.height=8;c.series[0].graphicalProperties.line.solidFill=TEAL;_cache_chart(c,list(range(1,len(us)+1)) or ['—'],[[home.cell(i,16).value for i in range(31,max(32,31+len(us)))]]);home.add_chart(c,'A31')
    r=48;merge(home,r,1,13,t('礼物数量与金币构成'),Font(size=13,bold=True,color=NAVY));heads(home,r+1,fields('单价区间|礼物个数|金币|数量占比|金币占比'))
    labels=['0–1','2–99','100–999','≥1,000']
    for i,(n,v) in enumerate(a['price_groups'],r+2):data_row(home,i,[labels[i-r-2],n,v,frac(n,qty),frac(v,total)],(4,5))
    # Horizontal 100% stacked chart: two rows, same 0–1 axis and shared colors.
    put(home,r,18,'');
    for j,label in enumerate(labels,19):put(home,r,j,label)
    for i,(label,den,idx) in enumerate([(t('礼物个数'),qty,0),(t('金币'),total,1)],r+1):
        put(home,i,18,label)
        for j,v in enumerate(a['price_groups'],19):put(home,i,j,frac(v[idx],den) or 0)
    c=BarChart();c.type='bar';c.grouping='percentStacked';c.overlap=100;c.add_data(Reference(home,min_col=19,max_col=22,min_row=r,max_row=r+2),titles_from_data=True);c.set_categories(Reference(home,min_col=18,min_row=r+1,max_row=r+2));c.y_axis.scaling.min=0;c.y_axis.scaling.max=1;c.y_axis.numFmt=PCT;c.visible_cells_only=False;c.width=23;c.height=8
    for s,color in zip(c.series,['D9E2E8','A5BCC7','6498A8','234C65']):s.graphicalProperties.solidFill=color;s.graphicalProperties.line.noFill=True
    _cache_chart(c,[t('礼物个数'),t('金币')],[[frac(v[0],qty) or 0,frac(v[1],total) or 0] for v in a['price_groups']]);home.add_chart(c,'A55')
    r=72;merge(home,r,1,13,t('时间趋势（已采集记录）'),Font(size=13,bold=True,color=NAVY))
    # Adapt the analysis level, not just bucket width; calendar grouping uses
    # the report timezone. Fine-grained observed intervals remain accessible.
    first=snapshot.scope.start or (snapshot.events[0].when if snapshot.events else None);last=snapshot.scope.end or (snapshot.events[-1].when if snapshot.events else None)
    days=(last-first).total_seconds()/86400 if first and last else 0
    grain='5m' if days<=1 else 'hour' if days<=2 else 'day' if days<=62 else 'month'
    trend=trend_rows(snapshot,grain,fill=True);flags=coverage_flags(snapshot,grain,trend);label=t({'5m':'5分钟','hour':'按小时','day':'自然日','month':'自然月'}[grain]);fmt='yyyy/mm/dd hh:mm' if grain in ('5m','hour') else 'yyyy/mm/dd' if grain=='day' else 'yyyy/mm'
    merge(home,r+1,1,13,t('自动适配粒度')+': '+label+' · '+t('空白或短横线表示没有已采集记录，不代表平台没有活动。'),Font(size=10,color=GRAY));home.row_dimensions[r+1].height=30
    spans=[(1,3),(4,5),(6,7),(8,8),(9,9),(10,11),(12,13)]
    for (lo,hi),heading in zip(spans,fields('区间开始 JST|金币|礼物个数|采集记录数|已识别人数|累计金币|区间状态')):
        merge(home,r+19,lo,hi,heading,Font(size=10,bold=True,color=WHITE),NAVY,Alignment(wrap_text=True,vertical='center'))
    home.row_dimensions[r+19].height=35
    offsets={offset_label(datetime.fromtimestamp(row[0],UTC),zone) for row in trend if not isinstance(row[0],date)}
    for i,row in enumerate(trend,r+20):
        k,wall,chartlabel,coins,units,count,people,running=row
        flagged=flags[i-(r+20)]
        st=t('未观察到记录') if coins is None else t('首尾区间可能不完整') if i in (r+20,r+19+len(trend)) else t('有记录・覆盖未验证')
        if flagged:st+=' · '+t('已知连接异常')
        for (lo,hi),v in zip(spans,[wall,coins,units,count,people,running,st]):
            merge(home,i,lo,hi,v,fill=WHITE if i%2 else PALE,align=default_align(isinstance(v,(int,float)),isinstance(v,str)))
        home.cell(i,1).number_format=fmt+(' "'+offset_label(datetime.fromtimestamp(k,UTC),zone)+'"' if len(offsets)>1 else '');home.row_dimensions[i].height=42 if flagged else 35;put(home,i,23,chartlabel);put(home,i,24,coins if not flagged else None);put(home,i,25,coins if flagged else None)
    c=BarChart()
    if any(flags):
        put(home,r+19,24,t('其他已采集金币'));put(home,r+19,25,t('已知连接异常区间金币'))
        c.grouping='stacked';c.overlap=100;c.add_data(Reference(home,min_col=24,max_col=25,min_row=r+19,max_row=max(r+20,r+19+len(trend))),titles_from_data=True);c.legend.position='b'
        cache_values=[[row[3] if not flag else None for row,flag in zip(trend,flags)],[row[3] if flag else None for row,flag in zip(trend,flags)]]
        c.series[1].graphicalProperties.solidFill='C58A47'
    else:
        c.add_data(Reference(home,min_col=4,min_row=r+19,max_row=max(r+20,r+19+len(trend))),titles_from_data=True);c.legend=None;cache_values=[[v[3] for v in trend] or [None]]
    c.set_categories(Reference(home,min_col=23,min_row=r+20,max_row=max(r+20,r+19+len(trend))));c.width=23;c.height=8;c.series[0].graphicalProperties.solidFill=TEAL;c.y_axis.scaling.min=0;c.display_blanks='gap';c.visible_cells_only=False;c.x_axis.tickLblSkip=max(1,len(trend)//12);_cache_chart(c,[v[2] for v in trend] or ['—'],cache_values);home.add_chart(c,'A75')
    if any(flags):merge(home,r+3,1,13,t('琥珀色表示存在已记录连接异常的区间，不代表确认遗漏礼物。'),Font(size=10,color=GRAY));home.row_dimensions[r+3].height=26
    if grain in ('day','month'):
        td=wb.create_sheet('12 '+t('时间明细'));fine=[]
        for fine_grain in ('hour','5m'):
            for row in trend_rows(snapshot,fine_grain,fill=False):
                k,wall,chartlabel,coins,units,count,people,running=row;fine.append((t('按小时' if fine_grain=='hour' else '5分钟'),wall,coins,units,count,people,running,offset_label(datetime.fromtimestamp(k,UTC),zone)))
        build_table(td,td.title,t('细粒度统计保留在时间明细页。'),fields('分组|区间开始 JST|金币|礼物个数|采集记录数|已识别人数|累计金币|时区偏移'),fine,[18,25,16,16,16,16,18,16],'TimeDetail',dates=(2,));link(merge(home,r+2,1,13,t('细粒度统计保留在时间明细页。')),td.title)
    for j in range(15,26):home.column_dimensions[col(j)].hidden=True
    if sum(v[3] or 0 for v in trend)!=total or sum(v[4] or 0 for v in trend)!=qty or sum(v[5] or 0 for v in trend)!=len(snapshot.events):raise ReportError('TREND_RECONCILIATION_FAILED')
    dr=max(96,r+22+len(trend));merge(home,dr,1,13,t('人员贡献分布'),Font(size=13,bold=True,color=NAVY));heads(home,dr+1,fields('分组|已识别人数|金币|金币占比'))
    groups=[('前3位',known_us[:3]),('第4–10位',known_us[3:10]),('其他',known_us[10:]),('未识别',[k for k in us if not u[k].latest.uid])]
    for ii,(label,keys) in enumerate(groups,dr+2):
        value=sum(u[k].coins for k in keys);data_row(home,ii,[t(label),len(keys) if label!='未识别' else None,value,frac(value,total)],(4,))
    heads(home,dr+7,fields('金币区间|已识别人数|金币|金币占比'))
    bands=[('≤10',[k for k in known_us if u[k].coins<=10]),('11–99',[k for k in known_us if 10<u[k].coins<100]),('100–999',[k for k in known_us if 100<=u[k].coins<1000]),('≥1,000',[k for k in known_us if u[k].coins>=1000])]
    for ii,(label,keys) in enumerate(bands,dr+8):
        value=sum(u[k].coins for k in keys);data_row(home,ii,[label,len(keys),value,frac(value,total)],(4,))
    merge(home,dr+12,1,13,t('已识别人数按稳定用户ID去重；未识别记录单独列出。'),Font(size=10,color=GRAY));home.row_dimensions[dr+12].height=27
    if snapshot.events:
        merge(home,dr+14,1,13,t('重复送礼人数及比例'),Font(size=13,bold=True,color=NAVY))
        for lo,hi,key,label in [(1,4,'room','跨直播间重复送礼者'),(5,9,'day','跨日期重复送礼者'),(10,13,'session','跨采集会话送礼者')]:
            stat=repeat_stats[key];merge(home,dr+15,lo,hi,t(label),Font(size=10,color=GRAY));merge(home,dr+16,lo,hi,stat['repeat'],Font(size=20,bold=True,color=TEAL));cell=merge(home,dr+17,lo,hi,frac(stat['repeat'],stat['eligible']),Font(size=12,color=NAVY));cell.number_format=PCT
        merge(home,dr+18,1,13,t('已知房间ID的送礼者为直播间指标分母；其余指标按已识别用户计算。'),Font(size=10,color=GRAY));home.row_dimensions[dr+18].height=32
        if len(snapshot.sessions)>1 or summary['observed_rooms']>1:
            room_ws=wb.create_sheet('13 '+t('直播间对比'));room_events=defaultdict(list)
            for e in snapshot.events:room_events[e.room].append(e)
            rows=[]
            for index,(room,es) in enumerate(sorted(room_events.items(),key=lambda x:(-sum(e.coins for e in x[1]),x[0])),1):
                coins=sum(e.coins for e in es);first=min(e.when for e in es);last=max(e.when for e in es)
                label=(first.astimezone(tz).strftime('%m/%d %H:%M')+' · '+str(index)) if room else t('未识别直播间')
                rows.append((label,loc(first),loc(last),len({e.session_key for e in es}),len({e.uid for e in es if e.uid}),sum(e.qty for e in es),coins,frac(coins,total),len(es),room))
            if sum(x[6] for x in rows)!=total or sum(x[5] for x in rows)!=qty or sum(x[8] for x in rows)!=len(snapshot.events):raise ReportError('ROOM_RECONCILIATION_FAILED')
            build_table(room_ws,room_ws.title,t('采集会话不等于平台直播间。'),fields('直播间对比|已计入首条记录 JST|已计入末条记录 JST|纳入采集会话|送礼人数|礼物个数|金币|贡献占比|采集记录数|房间ID'),rows,[24,24,24,19,16,16,18,15,17,27],'RoomCompare',pcts=(8,),dates=(2,3))
            if rows:
                c=BarChart();c.type='bar';c.title=t('直播间 TOP 10 · 金币排序');c.add_data(Reference(room_ws,min_col=7,min_row=4,max_row=4+min(10,len(rows))),titles_from_data=True);c.set_categories(Reference(room_ws,min_col=1,min_row=5,max_row=4+min(10,len(rows))));c.legend=None;c.width=22;c.height=8;c.series[0].graphicalProperties.solidFill=TEAL;c.y_axis.scaling.min=0;c.x_axis.scaling.orientation='maxMin';_cache_chart(c,[v[0] for v in rows[:10]],[[v[6] for v in rows[:10]]]);room_ws.add_chart(c,'A'+str(min(MAX_ROWS,len(rows))+7));room_ws.print_area=f'A1:J{min(MAX_ROWS,len(rows))+25}'
            room_ws.column_dimensions['J'].hidden=True
            link(merge(home,dr+19,1,13,t('直播间对比')),room_ws.title)
    home.print_area=f'A1:M{dr+19}';home.freeze_panes='A4';home.sheet_view.tabSelected=True;wb.active=0
    # Data bars on professional ranking tables: zero-to-one percentage scales.
    for ws,c,nrows in [(rank,'E',len(ranks)),(grank,'F',len(giftrows))]:
        if nrows:ws.conditional_formatting.add(f'{c}5:{c}{min(nrows,MAX_ROWS)+4}',DataBarRule(start_type='num',start_value=0,end_type='num',end_value=1,color=BLUE,showValue=True))
    # Guard presentation pages against accidental editing; data tables retain normal sorting/filtering.
    for ws in (home,lookup,notes):
        ws.protection.sheet=True;ws.protection.selectLockedCells=False;ws.protection.selectUnlockedCells=False
    lookup['B4'].protection=Protection(locked=False)
    for parts in matrix_groups:
        for i,ws in enumerate(parts[1:],1):
            target=wb.index(parts[0])+i;wb.move_sheet(ws,offset=target-wb.index(ws))
    if any(len(parts)>1 for parts in matrix_groups):
        ix=wb.create_sheet('14 '+t('矩阵索引'));setup_report(ix,ix.title,t('矩阵索引'),4,home.title);ix.column_dimensions['A'].width=42;ix.column_dimensions['B'].width=22
        for idx,ws in enumerate([w for parts in matrix_groups for w in parts],4):link(put(ix,idx,1,ws.title),ws.title)
        link(merge(home,28,1,13,t('矩阵索引')),ix.title)
        for parts in matrix_groups:
            for ws in parts:link(put(ws,3,4,t('矩阵索引')),ix.title)
    # Keep Excel datetime cells sortable; display the offset for mixed-offset
    # snapshots, including ambiguous local times. Raw UTC fields remain UTC.
    if variable_offset:
        for ws in wb.worksheets:
            for cell in list(ws._cells.values()):
                if isinstance(cell.value,datetime) and cell.number_format==DT and not(ws.title.startswith('09 ') and cell.column==16):
                    cell.number_format=DT+' "'+offset_label(cell.value.replace(tzinfo=tz,fold=cell.value.fold),zone)+'"'
    check_cancel(cancel)
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);fd,tmp=tempfile.mkstemp(suffix='.xlsx',dir=path.parent);os.close(fd)
    try:wb.save(tmp);_cache_lookup(tmp,cache,cancel);check_cancel(cancel);os.replace(tmp,path)
    finally:wb.close();Path(tmp).unlink(missing_ok=True)
    return path
