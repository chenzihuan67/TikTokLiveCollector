"""MCA Read Probe 0.2. Runs offline, one OOXML file at a time."""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import stat
import tempfile
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent


from openpyxl import load_workbook

SUMMARY = "场报总表 Summary Report"
USERS = "用户榜单 User ranking list"
UNALLOC = "未归属 Unallocated"
CAST = re.compile(r"主播([1-9]\d*) Cast\1$")
SLOT = re.compile(r"主播(\d+)/cast\1$")
MODES = json.loads((HERE / "mca_schemas.json").read_text("utf8"))
FILE = re.compile(r"(\d{4}-\d\d-\d\d \d\d_\d\d_\d\d)～(\d{4}-\d\d-\d\d \d\d_\d\d_\d\d)（([^（）]+)）")
GIFT = ["时间/time point","轮次/Round","主播昵称/cast nickname","送礼用户昵称/giver nickname","绑定关系/bound temporarily","礼物名称/gift","礼物数量/amount","礼物单价（抖币）/unit price（coin）","礼物总价（抖币）gift total amount（coins）","礼物归属过程/ records"]
RANK = ["排名/rank","用户昵称/giver nickname","用户id/User ID"]
USER_AMT = "送礼金额(抖币)/gift total amount(coins)"
CAST_AMT = "送礼金额（抖币）/gift total amount（coins）"
LEVELS = ["用户等级/user level","粉丝团等级/fan group level"]
TOTAL = "本场送礼总额（抖币）/gift amount（coins）"
COUNT = "本场送礼人数/giver amount"
START = "记录开始时间/start time"
END = "记录结束时间/end time"
DIMS = ["structure","gift","billing","time","mode"]
EMPTY = (None, "")


class Issue(Exception):
    def __init__(self, code, row=0, field="", review=False):
        self.code, self.row, self.field, self.review = code,row,field,review


def integer(value, row, field, signed=False):
    if not re.fullmatch(r"-?[0-9]+" if signed else r"[0-9]+", str(value)):
        raise Issue("invalid_integer", row, field)
    return int(value)


def stamp(value, row):
    if isinstance(value, datetime) and value.tzinfo is None:
        return value
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise Issue("unrecognized_time", row, "timestamp", True)


def header(rows, fields, exact=False):
    matches=[]
    for n,r in rows.items():
        if all(f in r for f in fields):
            if any(r.count(f)!=1 for f in fields):
                raise Issue("duplicate_header",n)
            matches.append((n,{f:r.index(f) for f in fields}))
    if len(matches)!=1:
        raise Issue("header_missing_or_ambiguous",0," | ".join(fields),True)
    n,idx=matches[0]
    if exact and sum(x not in EMPTY for x in rows[n])!=len(fields):
        raise Issue("unexpected_columns",n,review=True)
    return n,idx


def value(r,i):
    return r[i] if i<len(r) else None


def mapping(r,idx):
    return {k:value(r,i) for k,i in idx.items()}


def records(rows,fields):
    head,idx=header(rows,fields,True)
    for n,r in rows.items():
        if n>head:
            if any(v not in EMPTY and j not in idx.values() for j,v in enumerate(r)):
                raise Issue("unlabelled_data",n,review=True)
            yield n,mapping(r,idx)


def meta(rows,fields):
    n,idx=header(rows,fields)
    result=mapping(rows.get(n+1,()),idx)
    for f,v in result.items():
        if v in EMPTY:
            raise Issue("missing_metadata",n+1,f)
    return result


def load_rows(sheet):
    # Ignore inaccurate producer-supplied used-range metadata.
    sheet.reset_dimensions()
    rows={}
    for n,cells in enumerate(sheet.iter_rows(),1):
        if any(getattr(c,"data_type","") in ("f","e") for c in cells):
            raise Issue("formula_or_excel_error",n,review=True)
        r=tuple(c.value for c in cells)
        if any(v not in EMPTY for v in r):
            rows[n]=r
    return rows


def ledger(rows, member):
    field=CAST_AMT if member else USER_AMT
    totals=defaultdict(int);count=0;duplicates=[]
    fields=RANK+[field]+([] if member else LEVELS)
    for n,r in records(rows,fields):
        account=r[RANK[2]]
        if not isinstance(account,str) or not re.fullmatch(r"https://www\.tiktok\.com/@[^/?#\s]+",account):
            raise Issue("account_url_unverified",n,"account",True)
        if account in totals:
            duplicates.append(n)
        if r[RANK[1]] in EMPTY:
            raise Issue("missing_nickname",n,"nickname")
        integer(r[RANK[0]],n,"rank")
        for key in ([] if member else LEVELS):
            if r[key] not in EMPTY:integer(r[key],n,key)
        totals[account]+=integer(r[field],n,"coins");count+=1
    return totals,count,duplicates


class Audit:
    def __init__(self):
        self.dim=dict.fromkeys(DIMS,"UNCHECKED")
        self.issues=[]
        self.stats={}
        self.sheet="workbook"
    def check(self,dimension,fn):
        try:
            fn()
            self.dim[dimension]="PASS"
        except Issue as e:
            self.dim[dimension]="REVIEW" if e.review else "FAIL"
            self.issues.append((dimension,self.sheet,e.row,e.field,e.code))


def inspect(book,name,a):
    titles=book.sheetnames
    filename=FILE.fullmatch(name)
    marked=any(re.search(r"场报总表|Summary Report|用户榜单|User ranking list|未归属|^主播\d+ Cast",t,re.I) for t in titles)
    if not marked and not filename:
        for sh in book:
            sh.reset_dimensions()
            for _ in sh.values: pass
        return "NOT_MCA"
    if SUMMARY not in titles or USERS not in titles:
        raise Issue("core_sheet_missing",review=True)
    if len(set(titles))!=len(titles):raise Issue("duplicate_sheet")
    data={}
    for i,sh in enumerate(book,1):
        a.sheet=sh.title if sh.title in (SUMMARY,USERS,UNALLOC) or CAST.fullmatch(sh.title) or any(sh.title in d for d in MODES.values()) else "sheet#"+str(i)
        data[sh.title]=load_rows(sh)
    a.rows=data
    rows=data[SUMMARY]
    members=[t for t in titles if CAST.fullmatch(t) or t==UNALLOC]
    slots={}
    def structure():
        a.sheet=SUMMARY
        meta(rows,["采集设备的ID/Device ID","房间号/Room id","采集编号/Collection id"])
        slotrows=[(n,r) for n,r in rows.items() if any(SLOT.fullmatch(str(v)) for v in r)]
        if len(slotrows)!=1:raise Issue("slot_header",review=True)
        n,r=slotrows[0]
        for j,v in enumerate(r):
            if v in EMPTY:continue
            m=SLOT.fullmatch(str(v))
            if not m:raise Issue("unknown_slot_header",n,review=True)
            k=m[1];dest=UNALLOC if k=="0" else "主播"+k+" Cast"+k
            if dest in slots:raise Issue("duplicate_slot",n)
            slots[dest]=value(rows.get(n+1,()),j)
            if slots[dest] in EMPTY:raise Issue("missing_slot_name",n+1)
        if set(slots)!=set(members) or UNALLOC not in members:raise Issue("slot_sheet_inventory",n)
        for dest in members:
            if dest==UNALLOC:continue
            a.sheet=dest
            k=CAST.fullmatch(dest)[1]
            f="主播"+k+"昵称/cast "+k+" nickname"
            if meta(data[dest],[f])[f]!=slots[dest]:raise Issue("slot_name_mismatch")
    a.check("structure",structure)
    def gifts():
        a.sheet=SUMMARY
        amount=count=0
        for n,r in records(rows,GIFT):
            for j in (1,3,4,5):
                if r[GIFT[j]] in EMPTY:raise Issue("missing_gift_field",n,GIFT[j])
            if r[GIFT[1]]!="/":integer(r[GIFT[1]],n,"round")
            if r[GIFT[4]] not in ("自动绑定/auto bound","无绑定/Unbound"):raise Issue("unknown_binding",n,"binding",True)
            if r[GIFT[2]] not in EMPTY and r[GIFT[2]] not in slots.values():raise Issue("unknown_target",n,"cast",True)
            # No non-empty records string was represented in the reference corpus.
            if r[GIFT[9]] not in EMPTY:raise Issue("allocation_history_variant",n,"records",True)
            q,p,total=[integer(r[GIFT[j]],n,GIFT[j]) for j in (6,7,8)]
            if q*p!=total:raise Issue("quantity_times_price",n,"coins")
            amount+=total;count+=1
        a.stats.update(gift_rows=count,gift_coins=amount)
    a.check("gift",gifts)
    def bills():
        a.sheet=SUMMARY
        m=meta(rows,[TOTAL,COUNT]);reported=integer(m[TOTAL],0,TOTAL)
        a.sheet=USERS
        users,user_count,duplicates=ledger(data[USERS],False)
        duplicate_rows=[(USERS,n) for n in duplicates]
        count_issues=[]
        if user_count!=integer(m[COUNT],0,COUNT):count_issues.append((SUMMARY,"giver_count"))
        byaccount=defaultdict(int);cast_total=cast_rows=0
        if UNALLOC not in members:raise Issue("unallocated_sheet_missing")
        for t in members:
            a.sheet=t
            m=meta(data[t],[TOTAL,COUNT]); accounts,account_rows,duplicates=ledger(data[t],True)
            duplicate_rows.extend((t,n) for n in duplicates)
            coins=integer(m[TOTAL],0,TOTAL)
            if sum(accounts.values())!=coins:raise Issue("member_sheet_amount",0,TOTAL)
            if account_rows!=integer(m[COUNT],0,COUNT):count_issues.append((t,"member_giver_count"))
            for k,v in accounts.items():byaccount[k]+=v
            cast_total+=coins;cast_rows+=account_rows
        a.sheet="workbook"
        account_match = dict(byaccount)==users
        if not reported==sum(users.values())==cast_total:raise Issue("ledger_totals")
        a.stats.update(reported=reported,cast_rows=cast_rows,cast_sheets=len(members),user_rows=user_count)
        if "gift_coins" not in a.stats:raise Issue("gift_total_unavailable",review=True)
        if reported!=a.stats["gift_coins"]:raise Issue("gift_vs_ledgers")
        a.stats["four_way"]="PASS"
        for t,n in duplicate_rows:a.issues.append(("billing",t,n,"account","repeated_account_rows"))
        if not account_match:raise Issue("account_distribution")
        if count_issues:
            for sheet,code in count_issues[1:]:a.issues.append(("billing",sheet,0,COUNT,code))
            a.sheet,code=count_issues[0]
            raise Issue(code,0,COUNT,True)
        if duplicate_rows:raise Issue("repeated_account_requires_review",review=True)
    a.check("billing",bills)
    def times():
        a.sheet=SUMMARY
        m=meta(rows,[START,END]);start,end=[stamp(m[f],0) for f in (START,END)]
        if end<start:raise Issue("reversed_interval")
        if not filename:raise Issue("filename_interval_missing",review=True)
        first,last=[stamp(filename[i].replace("_",":"),0) for i in (1,2)]
        offset=first-start
        if offset!=last-end or offset not in (timedelta(),timedelta(hours=9)):
            raise Issue("unconfirmed_endpoints",0,"start/end",True)
        for n,r in records(rows,GIFT):
            if not start<=stamp(r[GIFT[0]],n)<=end:raise Issue("gift_outside_interval",n,"timestamp",True)
        a.stats["offset_hours"]=offset//timedelta(hours=1)
    a.check("time",times)
    def extensions():
        a.sheet="workbook"
        mode=filename[3] if filename else ""
        if mode not in MODES:raise Issue("unknown_mode",review=True)
        a.stats["mode"]=mode
        ext=MODES[mode]
        if set(titles)-{SUMMARY,USERS,*members}!=set(ext):raise Issue("mode_sheet_inventory",review=True)
        round_ids=set()
        for t,variants in ext.items():
            a.sheet=t;rr=data[t]
            if not rr and [] in variants:continue
            matches=[(n,r) for n,r in rr.items() if sorted(str(v) for v in r if v not in EMPTY) in variants]
            if len(matches)!=1:raise Issue("unknown_extension_header",review=True)
            head,h=matches[0]
            for n,r in rr.items():
                if n<head:
                    labels=[v for v in r if v not in EMPTY]
                    allowed={"Ranking List","改票记录/Vote Edit Log","主播榜单/Cast Rankings","模式：守擂有利/Beneficial to defender","3人模式"}
                    if len(labels)!=1 or labels[0] not in allowed:raise Issue("unknown_extension_preamble",n,review=True)
                    continue
                if n==head:continue
                if t in ("计票模式数据","轮次数据 Round data"):
                    fields=mapping(r,{k:i for i,k in enumerate(h) if k not in EMPTY})
                    rid=str(fields["轮数/round"])
                    if rid in round_ids:raise Issue("duplicate_round",n,"round",True)
                    round_ids.add(rid)
                    parts=[k for k in fields if re.match(r"(主播\d+收礼|守擂礼物|攻擂礼物|位置\d+礼物)金额",k)]
                    if parts:
                        totalfield=next(k for k in fields if k.startswith(("本轮金额","本轮总金额")))
                        if sum(integer(fields[k],n,k) for k in parts)!=integer(fields[totalfield],n,totalfield):
                            raise Issue("round_amount_distribution",n,totalfield)
                for j in range(max(len(r),len(h))):
                    f=value(h,j);v=value(r,j)
                    if f in EMPTY:
                        if v not in EMPTY:raise Issue("unlabelled_extension_data",n,review=True)
                        continue
                    if v in EMPTY:raise Issue("missing_extension_value",n,f,True)
                    if '时间/' in f:stamp(v,n)
                    elif any(token in f.lower() for token in ('nickname','winner','result','/over','mvp')):continue
                    elif f=='轮次/Round' and v=='/':continue
                    else:integer(v,n,f,signed=True)
        a.sheet=SUMMARY
        for n,r in records(rows,GIFT):
            rd=r[GIFT[1]]
            if rd!="/" and str(rd) not in round_ids:raise Issue("unlisted_gift_round",n,"round",True)
    a.check("mode",extensions)
    return "FAIL" if "FAIL" in a.dim.values() else "REVIEW" if any(x!="PASS" for x in a.dim.values()) else "OK"


