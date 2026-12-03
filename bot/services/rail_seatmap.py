"""Read-only railway seat geometry and selection rules."""
from html import escape
from math import isfinite
from decimal import Decimal, InvalidOperation
import re

CAR_TYPES={"RESERVED_SEAT":"Плацкарт","COMPARTMENT":"Купе","SEDENTARY":"Сидячий","LUX":"СВ"}
SEAT_TYPES={"LOWER":"нижнее","UPPER":"верхнее","SIDE_LOWER":"боковое нижнее","SIDE_UPPER":"боковое верхнее","SEDENTARY":"сидячее","LOWER_NEAR_WC":"нижнее у WC","UPPER_NEAR_WC":"верхнее у WC"}
FARES={"REFUNDABLE":"Возвратный","NON_REFUNDABLE":"Невозвратный"}


def seat_id(value):
    if type(value) not in (str,int):
        return None
    s=str(value)
    return s if re.fullmatch(r"[0-9A-Za-zА-Яа-я-]{1,12}",s) else None


def available_seats(car):
    rows={}
    duplicates=set()
    for seat in car.get("seats") or []:
        if not isinstance(seat,dict):
            continue
        n=seat_id(seat.get("number"))
        if n is None:
            continue
        if n in rows:
            duplicates.add(n)
        rows[n]=seat
    return {n:s for n,s in rows.items() if n not in duplicates}


def full_car(payload, number):
    if payload.get("seatmap_status")!="ok":
        raise ValueError("Seat map unavailable")
    cars=[c for c in payload.get("cars") or [] if isinstance(c,dict) and seat_id(c.get("car_number"))==number]
    if len(cars)!=1 or cars[0].get("seats_omitted_for_pagination"):
        raise ValueError("Incomplete car")
    return cars[0]


def nearby_groups(payload, count):
    if payload.get("seatmap_status")!="ok":
        return []
    result=[]
    for group_list in (payload.get("groups_by_car_type") or {}).values():
        for group in group_list:
            if not isinstance(group,dict):
                continue
            car=seat_id(group.get("car_number"))
            seats=[seat_id(n) for n in group.get("seat_numbers") or []]
            if car and len(seats)==count and all(seats) and len(set(seats))==count:
                result.append({"car":car,"seats":seats,"type":group.get("car_type"),"gender":group.get("gender")})
    return result[:12]


def common_fares(car, selected):
    """Adult pre-cart prices, one common fare for the whole party."""
    seats=available_seats(car)
    groups={g.get("group_index"):g for g in car.get("seat_groups") or [] if isinstance(g,dict)}
    totals=None
    for n in selected:
        seat=seats.get(n)
        if not seat or seat.get("gender") not in ("NO_GENDER","MIXED"):
            return {}
        group=groups.get(seat.get("group_index"),{})
        if group.get("is_gender") is True:
            return {}
        prices={}
        for fare in group.get("fares") or []:
            if not isinstance(fare,dict) or fare.get("fare_type") not in FARES:
                continue
            price=fare.get("price") or {}
            try:
                amount=Decimal(str(price.get("amount")))
            except (InvalidOperation,ValueError,TypeError):
                continue
            if price.get("currency")=="RUB" and amount.is_finite() and amount>0:
                kind=fare["fare_type"]
                prices[kind]=min(prices.get(kind,amount),amount)
        totals=prices if totals is None else {k:v+prices[k] for k,v in totals.items() if k in prices}
    return totals or {}


def _num(v):
    if type(v) not in (int,float) or not isfinite(v):
        raise ValueError("Invalid geometry")
    return float(v)


def _rect(pos,size,width,height):
    x,y,w,h=(_num(pos["x"]),_num(pos["y"]),_num(size["width"]),_num(size["height"]))
    if min(x,y)<0 or min(w,h)<=0 or x+w>width+1 or y+h>height+1:
        raise ValueError("Geometry outside canvas")
    # Rotate the longitudinal axis into a vertical mobile-friendly diagram.
    return y,x,h,w


def seatmap_html(car, selected):
    """Render only upstream coordinates. No inferred occupied seats or external SVG."""
    canvas=car.get("canvas") or {}
    width,height=_num(canvas["width"]),_num(canvas["height"])
    if not (1<=width<=3000 and 1<=height<=1000):
        raise ValueError("Unsupported canvas")
    seats=available_seats(car)
    if not seats:
        raise ValueError("No free seats")
    decks={}
    for n,s in seats.items():
        rect=_rect(s["position"],s["size"],width,height)
        decks.setdefault(str(s.get("deck") or ""),[]).append((n,s,rect))
    panels=[]
    for deck,rows in sorted(decks.items()):
        shapes=[]
        for n,s,(x,y,w,h) in rows:
            fill="#238a59" if n in selected else "#304d68"
            shapes.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="3" fill="{fill}" stroke="#8fa2bc" stroke-width=".5"/>')
            shapes.append(f'<text x="{x+w/2}" y="{y+h/2}" font-size="{min(w,h)*.43}" fill="white">{escape(n)}</text>')
        if len(decks)==1:
            for hint,items in (car.get("hints") or {}).items():
                if hint not in ("wc","conductor","cooler","garbage") or not isinstance(items,list):
                    continue
                for item in items:
                    try:
                        x,y,w,h=_rect(item,item,width,height)
                    except (ValueError,KeyError,TypeError):
                        continue
                    label={"wc":"WC","conductor":"П","cooler":"В","garbage":"М"}[hint]
                    shapes.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="2" fill="#435166"/>')
                    shapes.append(f'<text x="{x+w/2}" y="{y+h/2}" font-size="{min(w,h)*.40}" fill="white">{label}</text>')
        panel_width=min(440, max(180, int(height*1.6)))
        panels.append((f'<h3>Этаж {escape(deck)}</h3>' if deck else "")+
            f'<svg width="{panel_width}" viewBox="0 0 {height} {width}" xmlns="http://www.w3.org/2000/svg"><rect x="0" y="0" width="{height}" height="{width}" rx="8" fill="#17283c" stroke="#52657d"/><g text-anchor="middle" dominant-baseline="central">{"".join(shapes)}</g></svg>')
    title=escape("Вагон "+str(car.get("car_number"))+" · "+CAR_TYPES.get(car.get("car_type"),"Тип уточняется"))
    return '<!doctype html><meta charset="utf-8"><style>body{margin:0;background:#0b1320;font:18px Inter,Arial,sans-serif;color:#f3f6fb}.frame{width:600px;box-sizing:border-box;padding:20px;text-align:center}h2,h3{margin:8px}p{font-size:15px;color:#a8bed6}svg{display:block;margin:auto} .panels{display:flex;flex-wrap:wrap;justify-content:center;gap:12px}</style><div class="frame"><h2>'+title+'</h2><p>Синие — доступны · зелёные — выбраны</p><div class="panels">'+''.join('<div>'+p+'</div>' for p in panels)+'</div><p>Схема по координатам Туту. Отсутствующие места не показаны.</p></div>'


def ticketed_category(age, requirements):
    """Classify a passenger with a reserved seat using explicit provider rules.

    BABY (free without a seat) is a separate choice and must never be inferred.
    """
    if type(age) is not int or age<0 or not isinstance(requirements,list):
        raise ValueError("Invalid passenger requirements")
    rules={}
    for rule in requirements:
        if not isinstance(rule,dict):
            continue
        category=rule.get("passenger_type")
        if category not in ("ADULT","CHILD"):
            continue
        if category in rules or type(rule.get("max_age")) is not int or rule["max_age"]<0 or rule.get("needs_ticket") is not True or rule.get("chargeable") is not True:
            raise ValueError("Ambiguous ticketed age rule")
        rules[category]=rule["max_age"]
    if set(rules)!={"ADULT","CHILD"} or not rules["CHILD"]<rules["ADULT"]:
        raise ValueError("Ticketed age rules unavailable")
    if age<=rules["CHILD"]:
        return "CHILD"
    if age<=rules["ADULT"]:
        return "ADULT"
    raise ValueError("Age outside provider rules")


def ticketed_fares(car, assignments):
    """Sum prices by exact ordered seat/category pairs; no inferred discount."""
    if not assignments or len({str(n) for n,_ in assignments})!=len(assignments):
        return {}
    seats=available_seats(car)
    groups={}
    for g in car.get("seat_groups") or []:
        if isinstance(g,dict):
            key=g.get("group_index")
            if key in groups:
                return {}
            groups[key]=g
    totals=None
    for number,category in assignments:
        seat=seats.get(str(number))
        if category not in ("ADULT","CHILD") or not seat or seat.get("gender") not in ("NO_GENDER","MIXED"):
            return {}
        group=groups.get(seat.get("group_index")) or {}
        if group.get("is_gender") is not False:
            return {}
        prices={}
        for fare in group.get("fares") or []:
            if not isinstance(fare,dict) or fare.get("fare_type") not in FARES:
                continue
            price=fare.get("child_price" if category=="CHILD" else "price")
            if not isinstance(price,dict) or price.get("currency")!="RUB" or isinstance(price.get("amount"),bool):
                continue
            try:
                amount=Decimal(str(price["amount"]))
            except (InvalidOperation,ValueError,TypeError,KeyError):
                continue
            if amount.is_finite() and 0<amount<=10000000:
                kind=fare["fare_type"]
                if kind in prices and prices[kind]!=amount:
                    return {}
                prices[kind]=amount
        totals=prices if totals is None else {k:v+prices[k] for k,v in totals.items() if k in prices}
    return totals or {}


def free_infant_eligible(age, requirements):
    """Only an explicit provider BABY rule may authorize a free ticket."""
    if type(age) is not int or age<0 or not isinstance(requirements,list):
        return False
    rules=[r for r in requirements if isinstance(r,dict) and r.get("passenger_type")=="BABY"]
    if len(rules)!=1:
        return False
    rule=rules[0]
    return (type(rule.get("max_age")) is int and age<=rule["max_age"]
            and rule.get("needs_ticket") is True and rule.get("chargeable") is False)
