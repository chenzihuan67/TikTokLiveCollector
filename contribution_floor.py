"""Lower bound on the union of two nonnegative coin ledgers.

A time-stamped Collector amount can overlap a report only inside its inclusive
time window. A coin with no usable source time can overlap anywhere. Maximise
possible overlap (never infer actual duplicates), then subtract it once.
"""
from heapq import heappop, heappush


def event_bounds(when):
    if not when:return None,None
    if len(when)==10:return when+'T00:00:00',when+'T23:59:59'
    return when,when


def reconcile(events, reports):
    """Maximum possible shared coin amount for inclusive time windows of either source."""
    collector=sum(value for _,value in events)
    mca=sum(value for _,_,value in reports)
    windows=[(*event_bounds(when),0,value) for when,value in events]
    windows.extend((lo,hi,1,value) for lo,hi,value in reports)
    # Unknown time spans the whole horizon. Only verified disjoint windows exclude overlap.
    windows=sorted((lo or '',hi or '~',side,value) for lo,hi,side,value in windows if value>0)
    deadlines=sorted({hi for _,hi,_,_ in windows})
    pools=[[],[]]
    index=overlap=0
    for stop in deadlines:
        while index<len(windows) and windows[index][0]<=stop:
            _,end,side,value=windows[index]
            heappush(pools[side],(end,value))
            index+=1
        for side in (0,1):
            here,other=pools[side],pools[1-side]
            # At its last possible instant, use the opposite balance expiring first.
            # Any unused balance of this expiring item cannot match a future item.
            while here and here[0][0]==stop:
                _,amount=heappop(here)
                while amount and other:
                    end,capacity=heappop(other)
                    shared=min(amount,capacity)
                    overlap+=shared
                    amount-=shared
                    if capacity>shared:heappush(other,(end,capacity-shared))
    return collector+mca-overlap,collector,mca,overlap


def dated_periods(events,reports,precision=7):
    """Group months only when a report crosses a boundary; periods can be added safely."""
    buckets=[]
    ranges=[(stamp[:precision],stamp[:precision]) for stamp,_ in events if stamp]
    ranges.extend((lo[:precision],hi[:precision]) for lo,hi,_ in reports if lo and hi)
    for first,last in sorted(set(ranges)):
        if buckets and first<=buckets[-1][1]:
            buckets[-1][1]=max(buckets[-1][1],last)
        else:buckets.append([first,last,[],[]])
    from bisect import bisect_right
    starts=[v[0] for v in buckets]
    for stamp,amount in events:
        if stamp:buckets[bisect_right(starts,stamp[:precision])-1][2].append((stamp,amount))
    for lo,hi,amount in reports:
        if lo and hi:buckets[bisect_right(starts,lo[:precision])-1][3].append((lo,hi,amount))
    return [(a,b,*reconcile(c,m)[:3]) for a,b,c,m in buckets]


def source_second(raw,audience,history):
    # Conflicting clocks and timezone-free strings cannot prove which interval contains a gift.
    seconds=set()
    for field in ('create_time','event_time'):
        value=raw.get(field)
        if value is None:continue
        value=history._timestamp(value)
        try:
            from datetime import datetime
            parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
        except (TypeError,ValueError):continue
        if parsed.tzinfo is not None:
            seconds.add(parsed.astimezone(audience.JST).replace(tzinfo=None,microsecond=0).isoformat())
    if len(seconds)==1:return seconds.pop()
    days={stamp[:10] for stamp in seconds}
    return days.pop() if len(days)==1 else None


def exclude_empty_days(points, reports, gift_days, proof):
    """Tighten the global floor only where every report rules out the day."""
    from bisect import bisect_right
    from itertools import accumulate
    possible_days = set()
    fallback_windows = []
    for digest, lo, hi, _ in reports:
        if digest in gift_days:
            possible_days.update(gift_days[digest])
        else:
            fallback_windows.append(((lo or '')[:10], (hi or '~')[:10]))
    fallback_windows.sort()
    starts = [lo for lo, _ in fallback_windows]
    ends = list(accumulate((hi for _, hi in fallback_windows), max))
    outside = 0
    for stamp, coins in points:
        if not stamp:
            continue
        day = stamp[:10]
        index = bisect_right(starts, day) - 1
        if day not in possible_days and (index < 0 or ends[index] < day):
            outside += coins
    floor, collector, mca, overlap = proof
    overlap = min(overlap, collector - outside)
    return (collector + mca - overlap, collector, mca, overlap), outside


def build(source,db,allowed):
    import audience_analytics as audience
    import history_database as history
    from collections import Counter
    import json,hashlib
    db.execute('DELETE FROM contribution_proof')
    # Group by UID so a viewer present in several rooms is read only once.
    gift_days = {}
    for digest, day in db.execute("SELECT DISTINCT g.hash,substr(g.stamp,1,10) FROM gift_times g JOIN active a USING(hash) WHERE a.start IS NOT NULL AND a.end IS NOT NULL"):
        gift_days.setdefault(digest, set()).add(day)
    ids=db.execute("SELECT DISTINCT owner_uid FROM audience_mca WHERE owner_uid IS NOT NULL")
    for (uid,) in ids if allowed else ():
        if history._ACTIVITY():raise ValueError('直播期间暂停金额核对，停播后自动重试')
        events={}
        for ordinal,item in enumerate(audience._row_iter(source,uid,allowed)):
            if ordinal%256==0 and history._ACTIVITY():raise ValueError('直播期间暂停金额核对，停播后自动重试')
            if not item:continue
            row,raw,_=item
            if str(row['event_kind']).lower()!='gift' or not raw.get('projection_eligible',True):continue
            qty=audience._number(row['gift_quantity']);unit=audience._number(row['gift_diamonds'])
            if not qty or not unit:continue
            # The recording timestamp can be late. Only source event time proves separation.
            stamp=source_second(raw,audience,history)
            room=str(row['target'] or '').lower().lstrip('@')
            events.setdefault(room,Counter())[stamp]+=qty*unit
        for room,amounts in events.items():
            reports=list(db.execute('SELECT hash,lo,hi,coins FROM contribution_windows WHERE room=? AND identity=?',(room,uid)))
            if reports:
                points=list(amounts.items())
                windows = reports
                reports = [(lo, hi, amount) for _, lo, hi, amount in windows]
                proof, outside = exclude_empty_days(points, windows, gift_days, reconcile(points,reports))
                audit=json.dumps({'excluded_day_coins':outside,'months':dated_periods(points,reports),'days':dated_periods(points,reports,10)},separators=(',',':'))
                db.execute('INSERT INTO contribution_proof VALUES(?,?,?,?,?,?,?)',(room,uid,*proof,audit))
    plan=json.dumps(sorted(allowed))
    db.execute("INSERT OR REPLACE INTO meta VALUES('floor_plan',?)",(plan,))
    db.execute("INSERT OR REPLACE INTO meta VALUES('floor_plan_digest',?)",(hashlib.sha256(plan.encode()).hexdigest(),))
