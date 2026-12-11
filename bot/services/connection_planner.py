"""Conservative connection policy and bounded, independently priced multimodal search.

No reservations, payments, passenger data or invented schedules. Connection
windows are product policy, not carrier guarantees.
"""
import asyncio
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

# Known city IDs verified by the provider's public search responses.
# The list is deliberately small; never claim an exhaustive network search.
HUBS = (("Москва", "2657260", {"Москва","MOW","SVO","DME","VKO","ZIA","Moscow"}),
        ("Минск", "2657137", {"Минск","MSQ","Minsk"}),
        ("Санкт-Петербург", "2656915", {"Санкт-Петербург","Санкт Петербург","Питер","СПб","LED","Saint Petersburg","St Petersburg"}),
        ("Казань", "2656873", {"Казань","Kazan","KZN"}))
MAX_WAIT = 12 * 60
MODE_PAIRS = (("avia","railway"),("avia","bus"),("railway","avia"),("bus","avia"),("railway","bus"),("bus","railway"))
MAX_SEARCH_CALLS = 36
SEARCH_TIMEOUT = 45
SINGLE_ADULT = {"adults":1,"children":0,"infants":0}


def stamp(value):
    try:
        dt=datetime.fromisoformat(value)
        return dt if dt.utcoffset() is not None else None
    except (ValueError,TypeError):
        return None


def segments(row):
    legs=row.get("legs")
    if not isinstance(legs,list) or not legs:
        return []
    out=[]
    for leg in legs:
        if not isinstance(leg,dict) or not isinstance(leg.get("segments"),list) or not leg["segments"]:
            return []
        if not all(isinstance(s,dict) and s for s in leg["segments"]):
            return []
        out.extend(leg["segments"])
    return out


def _airport(segment,side):
    field="dep_iata" if side=="from" else "arr_iata"
    raw=segment.get(field)
    if isinstance(raw,str) and re.fullmatch(r"[A-Z]{3}",raw):
        return raw
    place=segment.get(side)
    if isinstance(place,dict):
        raw=place.get("iata") or place.get("airport_iata")
        return raw if isinstance(raw,str) and re.fullmatch(r"[A-Z]{3}",raw) else None
    if isinstance(place,str):
        matches=re.findall(r"\(([A-Z]{3})\)|,\s*([A-Z]{3})(?=,|\s|$)",place)
        codes={a or b for a,b in matches}
        if len(codes)==1:
            return codes.pop()
    return None


def flight_connection_status(row):
    """ok, long, risky or unknown; never count a return stay as a transfer."""
    segs=segments(row)
    if not segs:
        return "unknown"
    ref=row.get("checkout_ref") or {}
    if not isinstance(ref,dict):
        return "unknown"
    back=ref.get("return_departure_at")
    if back:
        positions=[i for i,s in enumerate(segs) if s.get("departure_at")==back]
        if len(positions)!=1 or positions[0]==0:
            return "unknown"
        split=positions[0]
    elif ref.get("is_round_trip") or any(l.get("label")=="return" for l in row["legs"]):
        return "unknown"
    else:
        split=None
    separate=bool(ref.get("is_multi_pnr") or ref.get("checkout_parts") or row.get("has_self_transfer") or row.get("is_multi_pnr")
        or any(isinstance(s.get("connection"),dict) and s["connection"].get("self_transfer") is True for s in segs))
    long=False
    for i,(a,b) in enumerate(zip(segs,segs[1:]),1):
        if i==split:
            continue
        arr,dep=stamp(a.get("arrival_at")),stamp(b.get("departure_at"))
        if not arr or not dep:
            return "unknown"
        gap=(dep-arr).total_seconds()/60
        if gap<=0:
            return "risky"
        ap,bp=_airport(a,"to"),_airport(b,"from")
        # A change of airports, or an unverified airport in a self-transfer,
        # needs a larger allowance. Do not equate missing flags with a guarantee.
        changed=bool(ap and bp and ap!=bp)
        if changed or separate:
            minimum=360 if changed or not (ap and bp) else 180
            if gap<minimum:
                return "risky"
        if gap>MAX_WAIT:
            long=True
    return "long" if long else "ok"


def price(row):
    info=row.get("price")
    if not isinstance(info,dict) or info.get("currency")!="RUB" or type(info.get("amount")) not in (int,float,str):
        return None
    try:
        p=Decimal(str(info["amount"]))
        return p if p.is_finite() and 0<p<=10_000_000 else None
    except (InvalidOperation,ValueError):
        return None


def single_leg(row,mode,day):
    if not isinstance(row,dict) or price(row) is None:
        return None
    segs=segments(row)
    ref=row.get("checkout_ref")
    if len(segs)!=1 or not isinstance(ref,dict) or not ref.get("offer_hash"):
        return None
    if ref.get("return_departure_at") or ref.get("is_round_trip") or ref.get("checkout_parts") or ref.get("is_multi_pnr"):
        return None
    from bot.services.travel_checkout import mode_of, MODES
    declared=mode_of(row)
    ref_mode=ref.get("transport") or ref.get("product_type")
    if (declared and declared!=mode) or (ref_mode and MODES.get(ref_mode)!=mode):
        return None
    s=segs[0]
    if mode!="bus" and not (s.get("voyage_no") or s.get("flight_number") or s.get("train_number")):
        return None
    dep,arr=stamp(s.get("departure_at")),stamp(s.get("arrival_at"))
    if not dep or not arr or arr<=dep or dep.date().isoformat()!=day or dep<=datetime.now(dep.tzinfo):
        return None
    if stamp(ref.get("departure_at"))!=dep or not s.get("from") or not s.get("to"):
        return None
    if any(row.get(k) and stamp(row[k])!=v for k,v in (("departure_at",dep),("arrival_at",arr))):
        return None
    if mode=="avia":
        counts=tuple(ref.get(k,d) for k,d in (("passengers_full",1),("passengers_child",0),("passengers_infant",0)))
        if counts!=(1,0,0) or any(type(n) is not int for n in counts):
            return None
    elif mode=="railway":
        if not ref.get("train_number") or not ref.get("segment_hash"):
            return None
    elif mode=="bus":
        from bot.services.ground_booking import bus_party_ref,ground_ref,bus_identity
        try:
            bus_party_ref(ref,SINGLE_ADULT)
            ground_ref("bus",ref)
            identity=bus_identity(row)
            if not all(identity.get(k) for k in ("departure_stop_id","arrival_stop_id","carrier","arrival_at")):
                return None
        except (ValueError,TypeError,KeyError,AttributeError):
            return None
    else:
        return None
    return dep,arr,s


def combine(first,second,mode1,mode2,origin,hub,destination,day1,day2):
    if (mode1,mode2) not in MODE_PAIRS:
        return None
    a,b=single_leg(first,mode1,day1),single_leg(second,mode2,day2)
    if not a or not b:
        return None
    gap=(b[0]-a[1]).total_seconds()/60
    # Six hours after flight arrival includes an estimated airport-city
    # allowance. Five hours before flight includes check-in and transfer.
    from bot.services.transfer_times import transfer_budget
    budget=transfer_budget(hub,mode1,mode2,a[2],b[2])
    minimum=budget["minimum"]
    if not minimum<=gap<=MAX_WAIT:
        return None
    return {"hub":hub,"wait_min":int(gap),"duration_min":int((b[1]-a[0]).total_seconds()/60),
            "transfer_min":budget["minutes"],"transfer_source":budget["source"],
            "minimum_wait_min":minimum,"extra_reserve_min":int(gap)-minimum,
            "price":str(price(first)+price(second)),
            "legs":[{"mode":mode1,"origin":origin,"destination":hub,"day":day1,"offer":first},
                    {"mode":mode2,"origin":hub,"destination":destination,"day":day2,"offer":second}]}


def _hub_matches(payload,side,hub_id):
    place=(payload.get("meta") or {}).get(side)
    other=(payload.get("meta") or {}).get("to" if side=="from" else "from")
    return (isinstance(place,dict) and str(place.get("geo_id"))==hub_id
            and (not isinstance(other,dict) or str(other.get("geo_id"))!=hub_id))


def _norm(s):
    return str(s).strip().casefold()


async def search_combined(client,origin,destination,day):
    """Bounded search over verified city IDs; deduplicate each route/date/mode request.
    Never report an exhaustive search. Return completed routes even on timeout.
    """
    day0=date.fromisoformat(day)
    if day0<date.today() or _norm(origin)==_norm(destination):
        return [],False
    hubs=[(name,hid) for name,hid,aliases in HUBS
          if _norm(origin) not in {_norm(x) for x in aliases}
          and _norm(destination) not in {_norm(x) for x in aliases}]
    sem=asyncio.Semaphore(6)
    partial=False
    calls={}
    results=[]
    async def lookup(mode,src,dst,d,side,hid):
        nonlocal partial
        try:
            async with sem:
                fn=getattr(client,{"avia":"search_avia","railway":"search_rail","bus":"search_bus"}[mode])
                raw=await asyncio.wait_for(fn(src,dst,d,page_size=30),timeout=15)
            if not isinstance(raw,dict) or not _hub_matches(raw,side,hid):
                partial=True
                return []
            meta=raw.get("meta") or {}
            if meta.get("has_more") is not False or meta.get("total_matched_exact") is False:
                partial=True
            return [r for r in raw.get("offers") or [] if single_leg(r,mode,d)]
        except Exception:
            partial=True
            return []
    async def cached(mode,src,dst,d,side,hid):
        nonlocal partial
        key=(mode,src,dst,d,side,hid)
        if key not in calls:
            if len(calls)>=MAX_SEARCH_CALLS:
                partial=True
                return []
            calls[key]=asyncio.create_task(lookup(*key))
        return await asyncio.shield(calls[key])
    async def through(hub,hid,m1,m2):
        nonlocal partial
        rows=await cached(m1,origin,hub,day,"to",hid)
        arrival_days=sorted({single_leg(r,m1,day)[1].date() for r in rows})
        days=sorted({d+timedelta(days=n) for d in arrival_days[:2] for n in (0,1)})
        if len(arrival_days)>2:
            partial=True
        async def onward(d):
            second_rows=await cached(m2,hub,destination,d.isoformat(),"from",hid)
            results.extend(c for first in rows for second in second_rows
                           if (c:=combine(first,second,m1,m2,origin,hub,destination,day,d.isoformat())))
        await asyncio.gather(*(onward(d) for d in days))
    tasks=[asyncio.create_task(through(hub,hid,m1,m2)) for hub,hid in hubs for m1,m2 in MODE_PAIRS]
    try:
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks),timeout=SEARCH_TIMEOUT)
    except TimeoutError:
        partial=True
    finally:
        for task in [*tasks,*calls.values()]:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks,*calls.values(),return_exceptions=True)
    # Prefer the desired 7–8 h air/ground or 3 h ground buffer on similar prices.
    def rank(r):
        first,second=(l["mode"] for l in r["legs"])
        target=450 if first=="avia" else 360 if second=="avia" else 180
        return (Decimal(r["price"]),r["duration_min"],r["transfer_min"] is None,abs(r["wait_min"]-target))
    ranked=sorted(results,key=rank)
    unique=[]
    seen=set()
    for r in ranked:
        sig=tuple((l["mode"],str(l["offer"]["checkout_ref"]["offer_hash"])) for l in r["legs"])
        if sig not in seen:
            unique.append(r); seen.add(sig)
    # Preserve the fastest and cheapest alternatives, not five copies of one pair.
    fastest=min(unique,key=lambda r:(r["duration_min"],Decimal(r["price"])),default=None)
    selected=unique[:4]
    if fastest is not None and fastest not in selected:
        selected.append(fastest)
    elif len(unique)>4:
        selected.append(unique[4])
    return selected,partial
