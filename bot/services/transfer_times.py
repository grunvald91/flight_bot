"""Node-specific reference times; estimates, not a live traffic or timetable API.

Source snapshots checked 2026-12-11. The Aeroexpress/Yandex public route
descriptions give typical travel time from the airport to a named terminal.
Use only exact terminal labels within the verified city. No reverse travel time
or transport operating hours are inferred from these one-direction sources.
"""
import re

# (airport IATA, ground mode, exact normalized terminal) -> minutes, source
_AEROEXPRESS = {
    ("SVO","railway","белорусский вокзал"): (51,"https://sheremetyevo.aeroexpress.ru/vokzaly/belorusskiy/"),
    ("SVO","railway","казанский вокзал"): (59,"https://sheremetyevo.aeroexpress.ru/vokzaly/kazanskiy/"),
    ("SVO","railway","ленинградский вокзал"): (59,"https://sheremetyevo.aeroexpress.ru/vokzaly/leningradskiy/"),
    ("SVO","railway","курский вокзал"): (61,"https://sheremetyevo.aeroexpress.ru/vokzaly/kurskiy/"),
    ("SVO","railway","киевский вокзал"): (67,"https://sheremetyevo.aeroexpress.ru/vokzaly/kievskiy/"),
    ("SVO","railway","павелецкий вокзал"): (70,"https://sheremetyevo.aeroexpress.ru/vokzaly/paveletskiy/"),
    ("SVO","bus","северные ворота"): (54,"https://sheremetyevo.aeroexpress.ru/vokzaly/severnye-vorota/"),
    ("DME","railway","белорусский вокзал"): (67,"https://domodedovo.aeroexpress.ru/vokzaly/belorusskiy/"),
    ("DME","railway","казанский вокзал"): (69,"https://domodedovo.aeroexpress.ru/vokzaly/passazhirskaya-kazanskaya/"),
    ("DME","railway","ленинградский вокзал"): (68,"https://domodedovo.aeroexpress.ru/vokzaly/leningradskiy/"),
    ("DME","railway","киевский вокзал"): (68,"https://domodedovo.aeroexpress.ru/vokzaly/kievskiy/"),
    ("DME","railway","павелецкий вокзал"): (49,"https://domodedovo.aeroexpress.ru/vokzaly/paveletskiy/"),
    ("DME","bus","северные ворота"): (85,"https://domodedovo.aeroexpress.ru/vokzaly/severnye-vorota/"),
    ("DME","bus","котельники"): (88,"https://domodedovo.aeroexpress.ru/vokzaly/avtovokzal-kotelniki/"),
}

def _label(value):
    if isinstance(value,dict):
        value=value.get("name")
    if not isinstance(value,str):
        return ""
    return " ".join(value.casefold().replace("ё","е").split())

def _moscow_terminal(segment,mode,side):
    name=_label(segment.get(side))
    # Rail names from Tutu: "Москва — Белорусский вокзал (2000006)".
    name=re.sub(r"\s*\(\d+\)$","",name).strip()
    name=re.sub(r"^москва\s*[—–-]\s*","",name)
    if mode=="bus":
        name=re.sub(r"^(?:международный\s+)?автовокзал\s+","",name)
        name=name.strip(' «»"')
    return name

def _airport(segment,side):
    place=segment.get(side)
    if isinstance(place,dict):
        code=place.get("iata") or place.get("airport_iata")
        return code if isinstance(code,str) and re.fullmatch(r"[A-Z]{3}",code) else None
    if isinstance(place,str):
        if re.fullmatch(r"[A-Z]{3}",place):
            return place
        matches=re.findall(r"\(([A-Z]{3})\)|,\s*([A-Z]{3})(?=,|\s|$)",place)
        codes={a or b for a,b in matches}
        if len(codes)==1:
            return codes.pop()
    return None

def transfer_budget(hub,mode1,mode2,arrival_segment,departure_segment):
    """Minimum gap in minutes. Reference travel time does not include delay,
    baggage or waiting for transport. Unknown routes get additional margin.
    The baseline is a product rule, never an official carrier guarantee.
    """
    base=360 if mode1=="avia" else 300 if mode2=="avia" else 180
    reference=None
    # Deliberately use only the published direction (airport -> ground).
    if hub=="Москва" and mode1=="avia" and mode2 in ("railway","bus"):
        reference=_AEROEXPRESS.get((_airport(arrival_segment,"to"),mode2,
                                    _moscow_terminal(departure_segment,mode2,"from")))
    if reference:
        minutes,source=reference
        # 4h for possible flight delay, baggage and boarding, plus a separate
        # 60 min for local transport intervals/terminal movement. The known
        # route may increase, but never lower, the existing six-hour minimum.
        reserve=240+60
        return {"minutes":minutes,"minimum":max(base,reserve+minutes),
                "source":source,"kind":"reference"}
    # No exact transfer estimate: reserve an extra hour and disclose the gap.
    return {"minutes":None,"minimum":base+60,"source":None,"kind":"unverified"}
