"""Ground booking contract, shared by Telegram launch and protected web form."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from bot.services.rail_seatmap import seat_id

RAIL_KEYS=("offer_hash","segment_hash","train_number","departure_at","departure_geo_point_id","arrival_geo_point_id","departure_station_code","arrival_station_code","car_number","seat_numbers","fare_type")
BUS_KEYS=("offer_hash","departure_id","arrival_id","departure_at","passengers","passengers_adult","passengers_child")


def ground_ref(mode, ref):
    if not isinstance(ref,dict) or mode not in ("rail","bus"):
        raise ValueError("Invalid ground offer")
    keys=RAIL_KEYS if mode=="rail" else BUS_KEYS
    clean={k:ref[k] for k in keys if k in ref and ref[k] is not None}
    if any(k not in clean or clean[k] in ("",None,[]) for k in keys):
        raise ValueError("Incomplete ground offer")
    identifiers=("offer_hash","departure_id","arrival_id") if mode=="bus" else ("offer_hash","segment_hash","train_number","departure_geo_point_id","arrival_geo_point_id","departure_station_code","arrival_station_code","car_number")
    if any(type(clean[k]) not in (str,int) or not str(clean[k]).strip() for k in identifiers):
        raise ValueError("Invalid reference")
    if not isinstance(clean["departure_at"],str):
        raise ValueError("Invalid departure")
    if mode=="bus":
        total,adults,children=(clean[k] for k in ("passengers","passengers_adult","passengers_child"))
        if any(type(n) is not int for n in (total,adults,children)) or not 1<=adults==total<=8 or children!=0:
            raise ValueError("Adult bus party required")
    else:
        seats=clean["seat_numbers"]
        if not isinstance(seats,list) or not 1<=len(seats)<=9 or any(seat_id(n) is None for n in seats) or len(set(map(str,seats)))!=len(seats) or clean["fare_type"] not in ("REFUNDABLE","NON_REFUNDABLE"):
            raise ValueError("Confirmed distinct rail seats required")
    departure=datetime.fromisoformat(clean["departure_at"])
    if departure <= datetime.now(departure.tzinfo):
        raise ValueError("Departure passed")
    return clean


def _money(amount):
    if isinstance(amount,bool):
        raise ValueError("Invalid amount")
    try:
        n=Decimal(str(amount))
    except (InvalidOperation,TypeError,ValueError):
        raise ValueError("Invalid amount") from None
    if not n.is_finite() or not 0<n<=10000000:
        raise ValueError("Invalid amount")
    return str(n)


def label(value):
    if isinstance(value,dict):
        value=value.get("name") or value.get("city_name") or value.get("code")
    return value.strip() if isinstance(value,str) else ""


def bus_payload(item, meta):
    ref=ground_ref("bus",item.get("checkout_ref"))
    if meta.get("party")!={"adults":ref["passengers_adult"],"children":0,"infants":0}:
        raise ValueError("Party mismatch")
    legs=item.get("legs") or []
    if len(legs)!=1:
        raise ValueError("One bus trip required")
    segments=legs[0].get("segments") or []
    if len(segments)!=1:
        raise ValueError("One bus segment required")
    seg=segments[0]
    carrier=label(seg.get("carrier") or item.get("carrier"))
    number=seg.get("voyage_no") or item.get("number") or "Номер не указан"
    price=item.get("price") or {}
    origin=label(seg.get("from") or legs[0].get("from"))
    dest=label(seg.get("to") or legs[0].get("to"))
    arrival=seg.get("arrival_at") or item.get("arrival_at")
    if not (carrier and number and origin and dest and arrival and price.get("currency")=="RUB" and (seg.get("departure_at") or item.get("departure_at"))==ref["departure_at"]):
        raise ValueError("Incomplete bus summary")
    identity=bus_identity(item)
    search_origin=meta.get("origin") or (item.get("checkout_ref") or {}).get("city_from")
    search_destination=meta.get("destination") or (item.get("checkout_ref") or {}).get("city_to")
    return {"product":"bus","checkout_ref":ref,"bus_identity":identity,"search_route":[search_origin,search_destination],"offer_summary":{"product":"bus","passenger_count":ref["passengers"],"from":origin,"to":dest,"carrier":carrier,"service":str(number),"departure_at":ref["departure_at"],"arrival_at":arrival,"price_amount":_money(price.get("amount")),"price_currency":"RUB","price_preliminary":True}}


def rail_payload(s):
    if type(s.get("count")) is not int or not 1<=s["count"]<=9 or len(s["selected"])!=s["count"]:
        raise ValueError("Seat count mismatch")
    ref=ground_ref("rail",{**s["checkout"],"car_number":str(s["car"]["car_number"]),"seat_numbers":list(s["selected"]),"fare_type":s["fare"]})
    details=s["details"]
    if any(str(ref[k])!=str(details.get(k)) for k in ("train_number","departure_at","departure_station_code","arrival_station_code")):
        raise ValueError("Rail reference mismatch")
    if not details.get("arrival_at"):
        raise ValueError("Arrival unknown")
    return {"product":"rail","checkout_ref":ref,"details_ref":details,"offer_summary":{"product":"rail","from":s["origin"],"to":s["destination"],"service":ref["train_number"],"departure_at":ref["departure_at"],"arrival_at":details["arrival_at"],"car_number":ref["car_number"],"seat_numbers":ref["seat_numbers"],"fare_family":ref["fare_type"],"price_amount":_money(s["confirmed_price"]),"price_currency":"RUB","price_preliminary":True}}


def checked_ground_payload(payload):
    mode=payload.get("product")
    ref=ground_ref(mode,payload.get("checkout_ref"))
    summary=payload.get("offer_summary") or {}
    if summary.get("product")!=mode or not all(summary.get(k) for k in ("from","to","service","arrival_at")) or summary.get("departure_at")!=ref["departure_at"] or summary.get("price_currency")!="RUB" or summary.get("price_preliminary") is not True:
        raise ValueError("Incomplete ground summary")
    _money(summary.get("price_amount"))
    departure=datetime.fromisoformat(ref["departure_at"])
    arrival=datetime.fromisoformat(summary["arrival_at"])
    if (departure.tzinfo is None)!=(arrival.tzinfo is None) or arrival<=departure:
        raise ValueError("Invalid arrival")
    if mode=="rail":
        details=payload.get("details_ref") or {}
        if any(str(ref[k])!=str(details.get(k)) for k in ("train_number","departure_at","departure_station_code","arrival_station_code")):
            raise ValueError("Rail reference mismatch")
        if summary.get("service")!=ref["train_number"] or summary.get("arrival_at")!=details.get("arrival_at") or summary.get("car_number")!=ref["car_number"] or summary.get("seat_numbers")!=ref["seat_numbers"] or summary.get("fare_family")!=ref["fare_type"]:
            raise ValueError("Seat or fare mismatch")
    elif not summary.get("carrier") or summary.get("passenger_count",1)!=ref["passengers"]:
        raise ValueError("Bus carrier or party mismatch")
    return ref


def ground_count(payload):
    ref=checked_ground_payload(payload)
    return len(ref["seat_numbers"]) if payload["product"]=="rail" else ref["passengers"]


def bus_identity(item):
    """Stable bus identity: route IDs alone identify a route, not a departure."""
    ref=item.get("checkout_ref") or {}
    legs=item.get("legs") or []
    if len(legs)!=1 or not isinstance(legs[0],dict):
        raise ValueError("Incomplete bus itinerary")
    segments=legs[0].get("segments") or []
    if len(segments)!=1 or not isinstance(segments[0],dict):
        raise ValueError("Incomplete bus segment")
    seg=segments[0]
    identity={k:str(ref[k]) for k in ("departure_id","arrival_id","departure_at")}
    for key,source in (("departure_stop_id","from_geo_point_id"),("arrival_stop_id","to_geo_point_id")):
        value=ref.get(key)
        other=seg.get(source)
        if value is not None and other is not None and str(value)!=str(other):
            raise ValueError("Bus stop mismatch")
        identity[key]=str(value if value is not None else other or "")
    identity.update(carrier=label(seg.get("carrier") or item.get("carrier")),
                    origin=label(seg.get("from") or legs[0].get("from")),
                    destination=label(seg.get("to") or legs[0].get("to")),
                    arrival_at=seg.get("arrival_at") or item.get("arrival_at"),
                    service=str(seg.get("voyage_no") or item.get("number") or ""))
    return identity


async def refresh_bus(payload,client):
    """Fail closed if the exact bus and reviewed party price cannot be verified."""
    ref=checked_ground_payload(payload)
    identity=payload.get("bus_identity") or {}
    route=payload.get("search_route") or []
    if len(route)!=2 or not all(isinstance(v,str) and v.strip() for v in route) or not all(identity.get(k) for k in ("departure_stop_id","arrival_stop_id","carrier","arrival_at")):
        raise ValueError("Fresh bus search context unavailable")
    matches={}
    for page in range(1,4):
        raw=await client.search_bus(*route,ref["departure_at"][:10],adults=ref["passengers_adult"],
                                    children=ref["passengers_child"],page=page,page_size=30)
        rows=raw.get("offers")
        if not isinstance(rows,list):
            raise ValueError("Incomplete bus results")
        for item in rows:
            try:
                if bus_identity(item)!=identity:
                    continue
                candidate=ground_ref("bus",item.get("checkout_ref"))
                if any(candidate[k]!=ref[k] for k in ("passengers","passengers_adult","passengers_child")):
                    continue
                price=item.get("price") or {}
                if price.get("currency")!="RUB":
                    continue
                matches[candidate["offer_hash"]]=(candidate,Decimal(_money(price.get("amount"))))
            except (ValueError,TypeError,KeyError,AttributeError):
                continue
        meta=raw.get("meta") or {}
        more=meta.get("has_more",meta.get("has_next",len(rows)>=30))
        if not more:
            break
    else:
        raise ValueError("Bus verification incomplete")
    if len(matches)!=1:
        raise ValueError("Bus not uniquely available")
    candidate,price=next(iter(matches.values()))
    if price!=Decimal(payload["offer_summary"]["price_amount"]):
        raise ValueError("Bus price changed")
    return candidate
