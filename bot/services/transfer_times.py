"""Node-specific reference times; estimates, not a live traffic or timetable API.

Source snapshots checked 2026-12-11. Public airport/operator references give
typical travel time between named terminals. Use only exact terminal labels
within the verified city. No reverse travel time or operating hours are
inferred from one-direction sources.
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
    if hub=="Минск" and {mode1,mode2}=={"avia","bus"}:
        airport=_airport(arrival_segment,"to") if mode1=="avia" else _airport(departure_segment,"from")
        ground=departure_segment if mode1=="avia" else arrival_segment
        terminal=_label(ground.get("from" if mode1=="avia" else "to"))
        terminal=terminal.replace("«","").replace("»","").replace('"',"")
        # Minsk Airport publishes the connection in both directions.
        if airport=="MSQ" and terminal in {"автовокзал центральный","минск — автовокзал центральный"}:
            reference=(60,"https://minskairport.com/transportation/")
    if hub=="Казань" and mode1=="railway" and mode2=="avia":
        # The city tourism portal identifies Kazan-1 and the station code
        # in its official timetable link; do not confuse Kazan-2 with Kazan-1.
        terminal=_label(arrival_segment.get("to"))
        if re.search(r"\(2060500\)$",terminal) and _airport(departure_segment,"from")=="KZN":
            reference=(30,"https://go.kzn.ru/reminder")
    if reference:
        minutes,source=reference
        # Four hours after a flight for delay, baggage and onward boarding,
        # or three hours before a flight for onward airport procedures, plus
        # a separate hour for local transport intervals and terminal movement.
        reserve=(240 if mode1=="avia" else 180)+60
        return {"minutes":minutes,"minimum":max(base,reserve+minutes),
                "source":source,"kind":"reference"}
    # No exact transfer estimate: reserve an extra hour and disclose the gap.
    return {"minutes":None,"minimum":base+60,"source":None,"kind":"unverified"}
